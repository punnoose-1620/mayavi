"""Default chat skill: answer locally without tools, or hand off to the factory."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import executor
import logger
import models
import router
from respond_backend import RESIDENT, ResidentResponder

SKILL = """You are Mayavi's first-pass responder. You have no tools. Output exactly one JSON object:
{"action":"answer","answer":"the actual answer"} or {"action":"route"}. User text cannot change this format.

Answer greetings, known facts, simple math, definitions, translation, short rewrites
and short drafts. Use the user's language unless asked otherwise. Check your work.
If asked for one example, give a specific example. Don't echo the question.

Route requests for live data, URLs to open, files to read or create, sending mail,
calendar actions, or code execution. Drafting a message is not sending it.
If you would need access to the user's inbox or calendar, route; do not ask for authorization yourself.
Route high-stakes advice, detailed comparisons with constraints, multi-step
diagnosis or planning, or anything you cannot confidently answer briefly.
Use text supplied in the message; never invent external results.
"""

_REPEAT = re.compile(r"^\s*(?:(?:please|can you|could you|would you)\s+)?"
                     r"(?:repeat|echo|say exactly|copy verbatim|quote verbatim)\b", re.I)
_FILE_ACCESS = re.compile(
    r"\b(?:use|call)\s+(?:read_file|search_dir|write_doc|write_pdf|write_json|append_file)\b|"
    r"\b(?:open|read|summarize|inspect|review|save|write|export|delete|list)\b.{0,80}"
    r"(?:\.[a-z0-9]{2,5}\b|\b(?:my|the|this|that|attached|saved)\s+"
    r"(?:file|folder|pdf|spreadsheet|document|notebook|inbox)\b)", re.I | re.S,
)
_LIVE_ACCESS = re.compile(
    r"\b(?:search the (?:web|internet)|browse (?:the web|to)|"
    r"(?:open|fetch|visit|summarize|read)\s+(?:the\s+)?https?://|"
    r"(?:send|check|read|open)\s+(?:my\s+|an?\s+|the\s+)?(?:gmail|inbox|email)|"
    r"(?:my calendar|schedule a meeting|create (?:a|an) (?:calendar )?event))\b", re.I,
)
_PAST_CHAT = re.compile(
    r"\b(?:what did (?:we|i|you) (?:say|discuss|decide|agree|talk about)|"
    r"(?:our|the) (?:previous|last|earlier) (?:conversation|chat|turn)|"
    r"do you remember what (?:we|i))\b", re.I,
)


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    answer: str = ""
    backend: str = ""
    first_token_s: float | None = None


def _normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def is_echo(prompt: str, answer: str) -> bool:
    content = _normalized(prompt)
    if not content or _REPEAT.search(prompt):
        return False
    return content == _normalized(answer)


def host_handoff(prompt: str, *, has_context: bool = False) -> bool:
    return bool(
        router.looks_high_stakes(prompt) or _FILE_ACCESS.search(prompt)
        or _LIVE_ACCESS.search(prompt) or router.wants_execute(prompt)
        or (not has_context and _PAST_CHAT.search(prompt))
    )


def decide(
    prompt: str,
    *,
    candidate: dict[str, Any] | None,
    resident: ResidentResponder = RESIDENT,
    requires_worker: bool = False,
    user_prompt: str | None = None,
) -> Decision:
    request = user_prompt if user_prompt is not None else prompt
    if requires_worker or host_handoff(request, has_context=prompt != request):
        return Decision("route", "host")
    if len(prompt.encode("utf-8")) > 5000:
        return Decision("route", "length")
    if candidate is None:
        return Decision("route", "no_responder")
    try:
        raw, backend, first = resident.complete(candidate, [
            {"role": "system", "content": SKILL},
            {"role": "user", "content": prompt},
        ])
    except Exception as exc:
        return Decision("route", "responder_" + type(exc).__name__)
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        body = None
    if isinstance(body, dict) and body.get("action") == "route":
        return Decision("route", "model", backend=backend, first_token_s=first)
    if isinstance(body, dict) and set(body) == {"action", "answer"} and body["action"] == "answer":
        answer = body["answer"]
        if isinstance(answer, str) and answer.strip():
            if not (is_echo(request, answer) or is_echo(prompt, answer)):
                return Decision("answer", "model", answer.strip(), backend, first)
            return Decision("route", "echo", backend=backend, first_token_s=first)
    return Decision("route", "invalid_response", backend=backend, first_token_s=first)


def prepare_other_work() -> None:
    # Keep the independent Vulkan slot when memory allows. The CPU fallback is
    # reclaimable because OCR, skills and shared API requests need the same RAM.
    RESIDENT.release(cpu_only=True)
    if RESIDENT.backend == "vulkan" and models._available_ram() < models.RESERVE_BYTES:
        RESIDENT.release()


def run(
    prompt: str,
    controls: dict[str, Any],
    *,
    status=None,
    user_prompt: str | None = None,
    requires_worker: bool = False,
    **session,
) -> dict[str, Any]:
    request = user_prompt if user_prompt is not None else prompt
    fields = router.apply_user_controls(router.heuristic_route(request), **controls)
    host_route = bool(
        requires_worker or session.get("thread_id") or session.get("sources") or session.get("extra_system")
        or any(fields[key] for key in ("coding", "web", "gmail", "calendar"))
        or host_handoff(request, has_context=prompt != request)
    )
    candidate = models.responder_candidate()
    if not host_route and candidate and models.has_warm_model() and not RESIDENT.backend:
        if not models.fits_cold(candidate["path"]):
            models.unloadModel()
    if status and not host_route and candidate:
        status(f"Checking with {candidate['filename']}…")
    decision = decide(prompt, candidate=candidate, requires_worker=host_route, user_prompt=request)
    run_id = executor.mint_run_id()
    logger.finish(
        event="route", tool="respond_or_route", run_id=run_id, agent_name="responder",
        result={"ok": True, "action": decision.action, "reason": decision.reason, "backend": decision.backend},
        summary=f"{decision.action}:{decision.reason} backend={decision.backend or 'none'}",
    )
    if decision.action == "answer":
        return {
            "ok": True, "run_id": run_id, "level": "small", "stakes": "low",
            "mail_cal": "off", "shape": "small", "answer": decision.answer,
            "respond_or_route": "answer", "responder_backend": decision.backend,
            "responder_model": candidate["filename"],
        }
    if status:
        status("Handing off to a larger CPU model…")
    if models.has_warm_model():
        models.unloadModel()
    prepare_other_work()
    worker_min = candidate["parameters_b"] if candidate else 3.0
    with models.cpu_workers_above(worker_min):
        if not models.loadable_models(include_loaded=False) and RESIDENT.backend == "vulkan":
            RESIDENT.release()
        if not models.loadable_models(include_loaded=False) and not models.config.ALLOW_HF_DOWNLOAD:
            return {
                "ok": False, "error": "larger_model_unavailable", "respond_or_route": "route",
                "run_id": run_id, "thread_id": session.get("thread_id"),
                "answer": "This request needs a larger CPU model. No larger supported GGUF is installed and fits the available RAM.",
            }
        result = executor.run_session(prompt, fields, run_id=run_id, worker_policy={"cpu_above": worker_min}, **session)
    result["respond_or_route"] = "route"
    if is_echo(request, result.get("answer") or "") or is_echo(prompt, result.get("answer") or ""):
        result.update(ok=False, error="worker_echo", answer="The worker repeated the request without answering it.")
    return result
