"""CLI entry: route a prompt, run the factory, print one answer."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import blackboard
import executor
import models
import router
import skills


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mayavi local committee runtime")
    parser.add_argument("prompt", nargs="*", help="User request")
    parser.add_argument("--no-model", action="store_true", help="Heuristic route + stub reply (no GGUF load)")
    parser.add_argument("--provider", choices=["google", "microsoft"], default=None)
    parser.add_argument("--json", action="store_true", help="Print the full run record as JSON")
    parser.add_argument(
        "--thread",
        default=None,
        metavar="thr_id",
        help="Attach a durable thread (runtime/state/threads). Raises a mapped-small run to medium.",
    )
    parser.add_argument("--code", action="store_true", help="Run the sequential coding committee")
    parser.add_argument("--skill", default="", help="Run a registered local skill by id. Example: career-ops")
    parser.add_argument(
        "--career-ops",
        action="store_true",
        help="Same as --skill career-ops. The local model scores. Node scripts only look up postings.",
    )
    parser.add_argument(
        "--humanizer",
        action="store_true",
        help="Same as --skill humanizer. One local rewrite of formal text.",
    )
    parser.add_argument(
        "--web",
        action="store_true",
        help="Live web search (CSE, then SerpAPI, then ScraperAPI). Does not pick the coding committee.",
    )
    parser.add_argument("--gmail", action="store_true", help="Give the agent Gmail tools")
    parser.add_argument("--calendar", action="store_true", help="Give the agent Google Calendar tools")
    parser.add_argument(
        "--repo",
        default=None,
        metavar="URL",
        help="GitHub repo https://github.com/owner/repo (coding only). Empty or invalid hides git tools.",
    )
    args = parser.parse_args(argv)
    prompt = " ".join(args.prompt).strip()
    skills.load()
    chosen: list[str] = []
    explicit = (args.skill or "").strip()
    if explicit:
        chosen.append(explicit)
    if args.career_ops and "career-ops" not in chosen:
        chosen.append("career-ops")
    if args.humanizer and "humanizer" not in chosen:
        chosen.append("humanizer")
    named = skills.prompt_selects(prompt)
    if named and named not in chosen and not args.code:
        chosen.append(named)
    if len(chosen) > 1:
        print("Use one skill at a time.", file=sys.stderr, flush=True)
        return 2
    skill_id = chosen[0] if chosen else ""
    if not prompt and not skill_id:
        parser.print_help()
        return 2
    if not prompt:
        prompt = "menu"
    if skill_id and args.code:
        print("Use a skill or --code, not both.", file=sys.stderr, flush=True)
        return 2
    if blackboard.wants_rename(prompt):
        if not args.json:
            print("working (rename notebook)…", flush=True)
        try:
            result = blackboard.rename_notebook_turn(
                prompt,
                lambda text: print(text, file=sys.stderr, flush=True),
                no_model=args.no_model,
                thread_id=args.thread,
            )
        except Exception as exc:
            print(_failure_text(exc), file=sys.stderr, flush=True)
            return 1
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            _print_run(prompt, result)
        return 0 if result.get("ok") else 1
    if skill_id:
        skill = skills.get(skill_id)
        if skill is None:
            print(f"Unknown skill: {skill_id}", file=sys.stderr, flush=True)
            return 2
        if not args.json:
            print(f"working ({skill.id}) — local model only…", flush=True)
        try:
            result = skill.run(
                skills.strip_marks(prompt),
                lambda text: print(text, file=sys.stderr, flush=True),
                no_model=args.no_model,
            )
        except Exception as exc:
            print(_failure_text(exc), file=sys.stderr, flush=True)
            return 1
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            _print_run(prompt, result)
        return 0 if result.get("ok") else 1
    generate_fn = stub_generate if args.no_model else None
    fields = _route_fields(prompt, args.no_model)
    fields = router.apply_user_controls(
        fields,
        coding=args.code,
        git_remote=args.repo,
        web=args.web,
        gmail=args.gmail,
        calendar=args.calendar,
    )
    if not args.json:
        if fields.get("coding"):
            print("working (coding committee) — sequential models, this can take a while…", flush=True)
        elif str(fields.get("stakes") or "") == "high":
            print("working (review committee) — sequential models, this can take a while…", flush=True)
        elif fields.get("web"):
            print("working (web search) — fetching live pages…", flush=True)
    try:
        result = executor.run_session(
            prompt, fields, generate_fn=generate_fn, provider=args.provider, thread_id=args.thread
        )
    except Exception as exc:
        print(_failure_text(exc), file=sys.stderr, flush=True)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        _print_run(prompt, result)
    return 0 if result.get("ok") else 1


FAILURE_TEXT = {
    "sandbox_leak": "Could not delete this run's sandbox. Remove it under runtime/sandboxes/ before the next run.",
    "log_write_failed": "The audit log could not be written, so this run was stopped. Check runtime/state/logs/.",
}


def _failure_text(exc: BaseException) -> str:
    """Operators get a sentence, not a traceback."""
    key = str(exc).strip()
    known = FAILURE_TEXT.get(key)
    if known:
        return known
    return f"Run stopped: {type(exc).__name__}: {key or 'no detail'}"


def _print_run(prompt: str, result: dict[str, Any]) -> None:
    answer = str(result.get("answer") or "").strip()
    print("---------- Prompt ----------", flush=True)
    print(prompt, flush=True)
    print("---------- Response ----------", flush=True)
    if answer:
        print(answer, flush=True)
    else:
        print("(empty — the model produced no user-facing answer)", flush=True)
    print("---------- Meta ----------", flush=True)
    print(
        f"ok={result.get('ok')} level={result.get('level')} "
        f"stakes={result.get('stakes')} mail_cal={result.get('mail_cal')} "
        f"run_id={result.get('run_id')}"
        + (f" shape={result.get('shape')}" if result.get("shape") else "")
        + (f" git={result.get('git_remote')}" if result.get("git_remote") else "")
        + (" web=on" if result.get("web") else "")
        + (f" thread_id={result.get('thread_id')}" if result.get("thread_id") else ""),
        flush=True,
    )
    board = result.get("committee")
    if isinstance(board, dict):
        vote = board.get("vote") or {}
        print(
            f"committee phase={board.get('phase')} round={board.get('round')} "
            f"shipped={board.get('shipped')} vote={vote}",
            flush=True,
        )
    for notice in result.get("notices") or []:
        print(NOTICE_TEXT.get(str(notice).split(":", 1)[0], str(notice)), flush=True)


NOTICE_TEXT = {
    "mail_connect_failed": "Mail/calendar consent did not complete, so this run had no inbox access.",
    "thread_not_found": "That thread id was not found under runtime/state/threads/, so this run did not attach a notebook.",
    "model_unavailable": "The worker GGUF did not load; the answer names the reason.",
    "web_not_configured": "Web search is off because this machine has no network.",
    "web_offline": "Web search is off because this machine has no network.",
    "web_search_failed": "Live search did not return results, so the answer used what the model already knew.",
    "web_fetch_empty": "Search found pages, but none of them could be fetched.",
    "claims_unverified": "Claims were not verified. Treat every number in the draft as unchecked.",
    "career_ops_claims": "The cover letter's claims were not verified. Treat every number in it as unchecked.",
    "career_ops_unscored": "The model did not return a score, so this reply is not a settled evaluation.",
    "claim_check": "Some lines are not backed by the candidate file.",
    "empty_profile": "Save your profile in Mayavi before scoring a job.",
    "humanizer_reverted": "The rewrite dropped a fact or changed the length too far, so the original text was kept.",
    "humanizer_too_long": "The text does not fit beside the rewrite rules in one pass, so it was kept as written.",
    "ocr_weights_missing": "Put Baidu Unlimited-OCR weights in models/UnlimitedOcr/ on this machine.",
    "ocr_failed": "The receipt photo could not be read.",
    "unsupported_image": "That photo type could not be decoded on the server.",
    "expense_totals": "The printed line items do not add up to the total, so nothing was saved.",
    "rename_no_notebook": "Select a notebook, then include /rename-notebook.",
}

GENERATE_TEXT = {
    "busy": "Another inference call holds the model lock; routing with the heuristic instead.",
    "ram_dropped": "Free RAM fell below the reserve mid-route; routing with the heuristic instead.",
}

ROUTER_FALLBACK_TEXT = {
    "low_ram": "Not enough free RAM for the router model; routing with the heuristic instead.",
    "not_found": "Router GGUF not found; routing with the heuristic instead. See README > Models to download it.",
    "llama_cpp_missing": "llama-cpp-python is not installed; routing with the heuristic instead.",
}


def _route_fields(prompt: str, no_model: bool) -> dict[str, Any]:
    if no_model:
        return router.heuristic_route(prompt)
    ram = models.checkRam("router")
    if not ram.get("ok"):
        print(ROUTER_FALLBACK_TEXT["low_ram"], file=sys.stderr, flush=True)
        return router.heuristic_route(prompt)
    loaded = models.loadModel("router")
    if not loaded.get("ok"):
        reason = str(loaded.get("error") or "")
        print(
            ROUTER_FALLBACK_TEXT.get(reason, f"Router model unavailable ({reason or 'unknown'}); routing with the heuristic instead."),
            file=sys.stderr,
            flush=True,
        )
        return router.heuristic_route(prompt)
    try:
        out = models.generate("router", messages=[{"role": "system", "content": router.ROUTER_SYSTEM}, {"role": "user", "content": prompt}], max_tokens=128)
        if not out.get("ok"):
            reason = str(out.get("error") or "unknown")
            print(GENERATE_TEXT.get(reason, f"Router did not answer ({reason}); routing with the heuristic instead."), file=sys.stderr, flush=True)
            return router.heuristic_route(prompt)
        return router.parse_router_output(out.get("text") or "")
    finally:
        models.unloadModel()


def stub_generate(run: Any, agent: Any, history: list[dict[str, str]]) -> str:
    stage = str(getattr(run, "web_stage", "") or "")
    if stage == "query":
        return json.dumps({"query": (run.user_prompt or run.intent or "search")[:80]})
    if stage == "urls":
        urls = [str(row.get("url") or "") for row in (getattr(run, "web_hits", None) or []) if isinstance(row, dict)]
        return json.dumps({"urls": [u for u in urls if u][:3]})
    if stage == "notes":
        return json.dumps({"notes": "stub live-search notes"})
    if stage == "answer":
        return json.dumps({"final": f"web: {run.intent or run.user_prompt}"})
    if getattr(run, "committee", None) is not None:
        return _stub_committee(run, agent, history)
    if not getattr(run, "coding", False) and (
        router.wants_execute(f"{run.user_prompt or ''} {run.intent or ''}")
        or router.wants_code_agent(f"{run.user_prompt or ''} {run.intent or ''}")
    ):
        return json.dumps({"final": executor.off_coding_draft(run)})
    tool_turns = sum(1 for m in history if m.get("role") == "tool")
    if run.level in {"medium", "large"}:
        body = f"{agent.role}: {run.intent}"
        if tool_turns == 0:
            kind = "draft" if agent.role in {"drafter", "builder"} else "critique"
            return json.dumps({"tool": "sendMessageToBlackboard", "args": {"kind": kind, "body": body}})
        if tool_turns == 1:
            return json.dumps({"tool": "sendMessageToBlackboard", "args": {"kind": "vote", "body": run.intent}})
        return json.dumps({"final": run.intent})
    return json.dumps({"final": f"(no local model) {run.intent}"})


def _stub_committee(run: Any, agent: Any, history: list[dict[str, str]]) -> str:
    stage = str(getattr(run, "committee_stage", "") or "")
    role = agent.role
    tools_done = sum(1 for m in history if m.get("role") == "tool")
    intent = str(run.intent or run.user_prompt or "hello").strip() or "hello"
    if stage == "vote":
        return json.dumps({"vote": "yes", "final": f"{role} yes"})
    if role == "manager" and stage == "phase0":
        return json.dumps(
            {
                "board_update": {
                    "features": f"{intent}; non-goals: network, secrets",
                    "architecture": "hello.py CLI",
                },
                "final": "phase 0 contract",
            }
        )
    if role == "coder":
        if tools_done == 0:
            return json.dumps(
                {
                    "tool": "sandbox_write",
                    "args": {"path": "hello.py", "content": "print('hello')\n"},
                }
            )
        return json.dumps({"board_update": {"code": "hello.py print hello"}, "final": "wrote hello.py"})
    if role == "tester":
        if tools_done == 0:
            return json.dumps({"tool": "executeScriptInSandbox", "args": {"path": "hello.py"}})
        return json.dumps(
            {
                "board_update": {"tests": [{"name": "hello", "feature": intent, "status": "pass"}]},
                "final": "tests pass",
            }
        )
    if role == "critique":
        return json.dumps({"board_update": {"critiques": ["none blocking"]}, "final": "no blockers"})
    if role == "evaluator":
        return json.dumps({"final": "bar met"})
    if role == "manager":
        return json.dumps({"call_vote": True, "final": "ready to vote"})
    if role == "documenter":
        return json.dumps({"board_update": {"docs": f"README: {intent}"}, "final": "documented"})
    return json.dumps({"final": "ok"})


if __name__ == "__main__":
    raise SystemExit(main())
