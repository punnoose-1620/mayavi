# Changelog

Hand-written. Nothing lands here automatically. Pending changes are listed under **Unreleased** and get a version when a release is declared.

Newest version first, below any unreleased changes.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Gmail and Calendar chat prompts can show **Authorize Google** when consent is needed. Sign in in a new tab and return to Mayavi to resume the same prompt; no model slot is held during sign-in.
- When a chat worker requests Gmail or Calendar mid-run, its response shows **Continue**. The server saves the run state and exact model identity, so the same browser can re-open the chat and resume days later without replaying completed tool steps.
- Career Search filter buttons show unpaginated totals by status. If totals are unavailable, the page still shows how many job cards are visible.
- **Mark as Applied** records the date after you submit manually on the employer’s website. It doesn’t send an application.
- Career Search now pre-fetches visible required and optional questions. Save draft answers before **Apply**, or use **Check application questions** on an older card without rebuilding its documents. If more questions appear during filling, Mayavi stops before submitting so you can review them.
- Generated résumés, cover letters, and match prose get two local editing passes: **Unslop** removes boilerplate, then **Humanizer** smooths the wording. The résumé and cover letter go through the claim check afterward.

### Changed

- Career Search loads the next page of jobs automatically as you scroll toward the end of the card list.
- Automatic Apply is no longer limited to Lever. Mayavi inspects rendered forms in Playwright Chromium and types verified answers into recognized fields. Login walls, CAPTCHAs, and forms Mayavi cannot verify still require a manual handoff. LinkedIn is unchanged.

### Fixed

- Invalid JSON in advisory match details no longer prevents Mayavi from saving résumé and cover letter PDFs that passed the claim check.

## [1.3.27] - 2026-12-08

**Reply composer.** Reply never writes into the prompt field. A note above the composer shows that you are replying; you can type first, then click Reply. The UI sends only the original turn id. The host looks that turn up and appends it to the new prompt for the worker. The You card still stores only what you typed, plus the nested pointer.

## [1.3.26] - 2026-12-08

**Rename notebook.** `/rename-notebook` or `\\rename-notebook` (any case) is a host gate. The larger RAM-ok GGUF proposes a new title from the notebook content, the original user prompt, and any hint in that message (what to reflect or which part to name). Workers cannot rename on their own. Select a notebook first. The pack folder path does not move.

## [1.3.25] - 2026-12-08

**Reply pointer.** Reply no longer pastes the previous message into the prompt. The You card shows a nested sub-card (Model/You, first one or two lines, folder or file, time taken). Click it to jump to that original message. A composer chip shows the pending reply until Send or cancel. Planner Reply also selects that notebook.

## [1.3.24] - 2026-12-08

**Planner writing.** The worker restates the job in its own words and writes a full plan (findings, recommendation, actions, unknowns) in whatever shape fits — trip, event, project, or decision. A pasted brief or a stub Goal is rejected. Planner loads the heaviest RAM-ok plan GGUF (Gemma 9B / Llama 8B before a 3B backup) and is allowed 2048 tokens per generate.

## [1.3.23] - 2026-12-08

**Planner tool JSON.** A worker `tool_calls` array is unwrapped and run as factory tools instead of being shown as the answer or written into `plan.md`. Pack source PDFs are no longer listed as Save-to-PDF rows under the folder chip (`plan.md` / `plan.pdf` stay as artifacts).

## [1.3.22] - 2026-12-08

**Planner folder chip.** The chat no longer lists every uploaded pack file under the turn. The user card shows the folder name and count. The bot card shows a clickable folder chip; a popup lists source files with Open and Save to PDF. `plan.md` stays the existing View / Download artifact.

## [1.3.21] - 2026-12-08

**Planner read_file.** Pack reads resolve a unique filename (exact, stem, or distinctive substring) instead of requiring a byte-for-byte `name`. A miss returns `not_found` / `ambiguous` plus the pack `files` list. `notes.pdf` in the worker prompt is no longer the example. Host does not overwrite `plan.md` with `The last tool failed (not_found).`

## [1.3.20] - 2026-12-08

**Planner web.** Web can stay on with Planner. `search_web` is capped at 15 searches this prompt and logs `type: search` (query plus result URLs) in the pack's `visits.json`. `browse_url` uses one resident Chromium tab and may dive only on URLs from the pack or brief (hop 0 first open, hops 1–10 same-site clicks; reloads and 30x do not spend a hop). Search-result URLs cannot start a Chromium dive. Same-site means hostname equals the seed's registrable domain or ends with `.` plus that domain. Each visit stores url, type, visits, ok, error, and a content hint. Hard fails (captcha, 403, 404) are never reopened; offline/timeout retries do not spend a hop. Follow-up recrawl of a successful browse is 2 hops and 2 retries and does not spend the 15/10 caps. Playwright missing is `chromium_unavailable`. Factory `web_research.gather` is skipped on Planner so the worker owns the 15 searches. Net down turns the Planner checkbox orange; pack and brief still work.

## [1.3.19] - 2026-12-08

**Planner** skill checkbox (`GET /skills`). Exclusive with Coding / Job / Expenses / Update profile / other skills. A folder is optional: the browser uploads file bytes plus a name for logs, and never asks the host to open a client path. The host stores a durable pack at `runtime/outputs/<device>/planner/<slug>/` with `task.json`, source files, and `plan.md`. The notebook title is the topic plus month-year (current month if the prompt has no date). Planner on with no notebook mints one; a planner notebook selected without the checkbox still runs Planner; later uploads merge into that pack. Factory workers get filename-only `read_file` / `search_dir` and `update_plan` (no `write_doc` / `write_pdf`). `/finalize` or `\finalize` (any case) converts `plan.md` to `plan.pdf` on the host (tables/headers, 2 MB cap). Thin PDF pages run Unlimited-OCR once, then unload, then the GGUF. Clicking an older planner reply selects that notebook.

## [1.3.18] - 2026-12-08

Patent relevance stays a host skill (`python main.py --skill patent_relevance`, or `POST /turns` with `"skill": "patent_relevance"`). It is no longer a chat checkbox (`GET /skills` omits it). In chat or a CLI prompt, include `/patent-relevance` or `\patent-relevance` (any case) to select it. Coding, Job, Expenses, and Update profile still win over that mark.

## [1.3.17] - 2026-12-07

Composer paperclip and camera sit inside the prompt field. The paperclip opens a bubble (file / folder). The camera asks for permission and opens a live preview; if that is not available it falls back to the image picker. Attachments list between the options grid and the composer. One photo at a time (`1 image selected`); the camera icon hides until that chip is cleared. Send still submits. Select file / folder / Take receipt photo are gone from the options row; Coding's project folder stays next to GitHub.

## [1.3.16] - 2026-12-07

**Expenses** checkbox (exclusive with Coding / Job / Update profile / skills). The phone only takes and uploads a photo (`capture="environment"`); the host converts HEIC/JPEG/WebP, perspective-crops, and binarizes. If a photo is present the host runs Baidu Unlimited-OCR from `models/UnlimitedOcr/`, unloads it, then extracts English fields with the local GGUF (OCR text + user note). If no photo, OCR is skipped and the GGUF sees the typed note only. One Atlas `expenses` row per receipt (`items` JSON, host Decimal math slack 0.05, total > 0.5, one retry). Photos never go to Atlas. `server_id` is this machine's physical identity (machine-id, hostname, OS, logged-in user), not an env var. Categories are a soft list in the prompt; rare shops may use a new token. `addLentEntry` forces `category: Lent`. Returns use `updateLentEntry`. No expenses list UI this pass.

## [1.3.15] - 2026-12-07

Durable Atlas writes go to Mongo when the cluster is up and to a local offline queue when it is not. A 6-hour host worker probes internet (`search.net_ok`) and Atlas (`connectToDb`, 10s), then flushes the queue using each row's original `time` / `created`. A failed flush leaves the local row. Header **Net** / **DB** flags come from `GET /health` (not `.env`). Web, Gmail, Calendar, Career-ops URL/scan, and `git_push` follow the Net flag; Career-ops stays usable offline with a yellow checkbox. Notebooks are stored in the `notebooks` collection when Atlas is up; factory workers get read-only `list_notebooks` / `get_notebook` (the host still creates and distills cards). Chat jsonl is no longer dual-written while Atlas is connected.

## [1.3.14] - 2026-12-07

Patent–product relevance skill (`src/skills/patent_relevance.py`), registered in `skills.registry.load()`. UI checkbox via `GET /skills`; CLI via `python main.py --skill patent_relevance`. Paste one JSON object with patent metadata, claim features, and candidate products (`product_name` / `company` / `url`). The local GGUF returns JSON only: per-product `score`, label (`strong` / `plausible` / `weak` / `unrelated`), matched features, and a short rationale. Scoring is skeptical (feature overlap over brand fame; same-field cousins stay weak, not unrelated). No sibling checkout or extra env var is required.

## [1.3.13] - 2026-11-30

When `MAYAVI_MONGO_URI` is set, the host stores professional profiles, chat turns, job PDFs, and audit events in Atlas. `GET /history` loads that device's turns with `getEntryByFilter` (no PDF bytes). Job Download buttons come back from `referenceId`; `/download?ref=` fetches bytes on click. Profile email is required (same regex on the profile page, red Email row when missing). `watchActive` polls `GET /active` (local) instead of Atlas. Empty URI keeps the current files. Chroma, coding `/keep` outputs, notebooks, and skill files stay on disk. Agents never import `database.py` / `persist.py`.

## [1.3.12] - 2026-11-30

Host-only `src/database.py` for Atlas: collections `audit`, `logs`, `documents`, `profiles`. `loadConnectionParamsFromEnv` reads `MAYAVI_MONGO_URI` / `MAYAVI_MONGO_DB`. `connectToDb` pings and does not log the URI. CRUD is `getEntryById`, `getEntryRange` (on `time`), `createEntry` (honors `_id` so a PDF can use the turn/`run_id`), `updateEntry` (`$set` by `_id`), `getByKey` / `updateByKey` (equality filters, like SQL WHERE, including an AND dict of fields). Not wired to chat, local audit files, or the profile board yet. Agents cannot import it.

## [1.3.11] - 2026-11-30

Chat and profile stay one HTML file each. A compact layout turns on below 640px wide, or on a short landscape phone (height ≤ 500px and width ≤ 960px). Phone chat pins the composer at the bottom, tucks Coding/Web/notebook/file controls behind **Options**, uses 44px tap targets and 16px fields so iOS does not zoom, sizes the column to `visualViewport` so the keyboard does not cover Send, and hides folder picks when the browser has no directory picker. Enter still sends on desktop; on compact it inserts a newline. Profile fold rows and Save stick to the same compact rules.

## [1.3.10] - 2026-11-29

`POST /v1/chat/completions` is on the LAN. Auth is `MAYAVI_COMPLETIONS_TOKEN` (`Authorization: Bearer` or body `token`). Unset token returns 503; a bad token returns 401. Peer IP and User-Agent are appended to `runtime/state/completions.jsonl` (the secret is never logged). The door picks the largest GGUF that fits free RAM, uses its own busy lock, and does not share `_BUSY` with the HTML chat. `/turns` and `/agent-turns` return 409 `busy` when no GGUF passes the RAM gate.

## [1.3.9] - 2026-11-28

A reply that starts with `{` or `[` stays one JSON code block even when the blob is invalid. The formatter no longer pulls a nested array out and leaves the broken wrapper as a paragraph.

## [1.3.8] - 2026-11-28

Profile save drops duplicate skills. Comparison folds case and collapses space between words; the first original spelling is kept. The skills field commits chips on comma, paste (including Ctrl+V and Ctrl+Shift+V), and Enter.

## [1.3.7] - 2026-11-28

Chat answers pretty-print JSON in the same labeled code block as fenced source. A reply that is one JSON object or array, a `json` fence, or a JSON object/array in the markdown, is indented and shown as `data-lang="json"`. Invalid JSON is left as written.

## [1.3.6] - 2026-11-28

Live search no longer needs API keys when the host has outbound internet. `search.webSearch` chains CSE, SerpAPI, ScraperAPI, then DuckDuckGo HTML (`html_search`: HTTP GET first, Playwright Chromium only if that page is empty or blocked). `/web-status` is `available` when `net_ok()` is true. Result fetches stay `get_url`. `google.com/search` is not a backend.

## [1.3.5] - 2026-11-28

`POST /logs` for LAN debugging. Body is JSON: `type` (`audit` / `chat` / `process`), optional `from` / `to` / `limit` / `run_id` / `status` / `thread_id` / `grep` / `device`. Auth is `MAYAVI_DEBUG_TOKEN` in the body or `Authorization: Bearer`. Unset token returns 503; a bad token returns 401. `audit` reads daily `.mayavi.log` files in a 48-hour window. `chat` reads that device's `session.jsonl` (answers capped). `process` tails `runtime/state/ui.log` (`from` / `to` ignored). Agents cannot call this.

## [1.3.4] - 2026-11-27

Local Chroma under `runtime/state/chroma/`. On UI start the host opens PersistentClient, reindexes `session.jsonl` tapes (skipping ids already stored), and indexes each new chat/skill turn. Retrieved notes include the turn timestamp. Chat jsonl stays the source of truth; there is no extra GGUF summary pass.

## [1.3.3] - 2026-11-23

Career-ops `max_tokens` is the generation cap, not a fixed 2048. The GGUF for that door loads a context window sized to prompt plus that cap (4k / 8k / 16k / 32k). Factory chat still uses 4096 context and 512 new tokens. Rolling history is unchanged and is not used on `/v1/chat/completions`.

## [1.3.2] - 2026-11-23

`POST /v1/chat/completions` for career-ops on the loopback UI server. One independent generation: full caller system prompt, no router, no tools, no workbook. Incoming `model` is ignored; Mayavi picks a ready GGUF. `stream: true` is SSE deltas then `stop` / `[DONE]`. `stream: false` is a single assistant JSON message. Failures are non-200 plain text. `POST /agent-turns` is unchanged.

## [1.3.1] - 2026-11-23

Repo layout. Python lives in `src/` (`app.py` / `main.py` stay at the root and put `src/` on `sys.path`). Installers live in `scripts/`. Markdown other than `README.md` lives in `documentation/`. Live data (`input/`, `outputs/`, `state/`, `sandboxes/`) lives under `runtime/`. GGUFs stay in `models/`. Stdio MCP is `python src/mcp_server.py`.

## [1.3.0] - 2026-11-23

Skill packs and a coding/sandbox split. Worker system prompts live in `static_prompts.py` (coding roles in `coding/prompts.py`). The factory binds capability packs from `mcp/` in-process (`{"tool":…}` unchanged). Stdio `python mcp_server.py` still requires `device`; `--packs web,profile,files.read,files.write` mounts those extra doors (`python -m mcp` is the same entry). Sandbox, board, mail, calendar, and git stay factory-only. Sandbox jail primitives moved to `sandbox/`. The sequential coding committee moved to `coding/` (same six roles, same round order, same tester-only execute and ship lock). The manager cannot invent roles or packs. Job / profile HTML still uses `career.py`; those prompts now live in `static_prompts.py`.

## [1.2.2] - 2026-11-23

Host memory index. Chat logs and notebook JSON stay the source of truth. Chroma under `state/chroma/` is a per-device search index (`turn` / `card`). On each turn the host retrieves a short pack and pins it; the model does not query Chroma. `python mcp_server.py` exposes `list_notebooks`, `get_notebook`, `search_memory`, and `read_log_span` (device required).

## [1.2.1] - 2026-11-23

`POST /agent-turns` is for other programs on this box. Body is `device`, `agent`, `user`, optional `system`, `web`, and `coding`. Each device + agent name shares one durable workbook (`agent_<slug>.json`) that is updated after every turn, including small jobs. Caller `system` is appended under host rules. Same busy lock as the HTML chat. JSON in, JSON out.

## [1.2.0] - 2026-11-22

Chat UI tenancy is per device on the LAN, not per IP and not a shared notebook list.

- `GET /whoami` sets an HttpOnly `mayavi_device` cookie. On the same Wi-Fi the server hashes the client's MAC (ARP/NDP) so reconnects and DHCP renewals keep the same slice. Loopback and guests fall back to the cookie or a claimed UUID.
- History, job resume, operator board, notebooks, and keep folders live under that device id. `GET /threads` only lists that device's cards. Keep/download URLs must stay inside `outputs/<device>/…`.
- `python app.py --host 0.0.0.0` binds the LAN so phones can reach it. Default remains `127.0.0.1`.
- IP is still written to `meta.jsonl` and the tenant index `seen_ips` list. It is never used to look up a session.

## [1.1.0] - 2026-09-28

Large runs split into two loops. **Coding** is an operator control (CLI `--code`, UI checkbox), not a router guess. High stakes without coding restores the builders + executor **review** committee. Coding plus high stakes stays sequential.

### Routing

- The router no longer emits `needs_code_exec`. It still decides `stakes`, `file_ops`, `web_ops`, `mail_cal`, and `intent`. It is told to keep `web_ops` at 0; live search is an operator control.
- Operator coding → sequential committee (`shape=coding`). Else high stakes → review (`shape=review`). Else `file_ops=3+` → medium. Else small. Router `web_ops` never picks the tier.
- Coding forces `mail_cal=off`. File gating is unchanged. Live web tools and the factory search pass run only when operator **web** is on, including medium and large.
- The factory clamps router `stakes=high` unless the prompt matches legal/official/medical/financial marks. A flashy HTML page stays **small**.
- Small/medium HTML/JS/snippet prompts pick a **code-tagged** drafter. They do not open a sandbox. The operator coding flag is still the only way into the sequential committee. Without that flag the factory still returns the snippet and says it is not tested; a run/test/sandbox ask says it cannot test until Coding is selected.

### Operator web search

- UI **Web** checkbox (left of Coding) and CLI `--web`. `GET /web-status` reports `{configured, online, available}` and never includes keys. The checkbox is disabled when search is unavailable.
- Factory pipeline: small router GGUF writes a query → CSE, then SerpAPI, then ScraperAPI → pick up to three URLs → `get_url` pages 1–2 → digest. Small runs have a larger worker answer that digest in chunks. Coding and review pin the digest, then run as before.
- Medium and large do not get `search_web` / `get_url` unless that Web control is on. Router `web_ops` is ignored for tools and for picking medium.
- `search.py` skips `google.com` result rows. Keys are never logged.

### Coding committee

- Roles, one at a time: manager (phase-0 contract, then plans) → coder → tester → critique → evaluator → vote. Documenter transcribes after a commit and does not vote.
- Shared **board** with locked writers: coding rules, features/targets/baselines, architecture, code (paths + last diff), tests, critiques (open/score/status), commits + last push, docs.
- Each agent sees a **view** of the board, not the whole dump. Long views are **chunked** for 4096-token workers (`viewCommitteeBoard` pages).
- Votes are role-scoped. ≥4/5 copies the sandbox to keep and **commits**. 5/5 marks the phase complete. **Push every 5 commits** (or on stop) only when a valid GitHub URL was given. `COMMITTEE_MAX_ROUNDS` caps the loop.
- Tester is the only coding role that executes. Coder is the only coding role that `sandbox_write`s.
- `models.json` `use` tags include `manage`, `test`, `critique`, `evaluate`, `document`. The picker skips a GGUF that fails the RAM check so a 14B miss falls through to 7B/8B or the 3B backup.
- `--no-model` drives the same sequential loop with stubs.
- If phase 0 does not land a contract, the factory seeds features from the user prompt. Empty board updates do not wipe a filled section.
- If a GGUF template rejects `system`, that text is folded into the first user message.

### Review committee

- High stakes, coding off: keep folder, blackboard, three builders plus an executor. **No sandbox.** Writers (`write_doc` / PDF / JSON) go to the keep folder immediately.
- Majority blackboard **ship** vote records that the keep folder shipped. No git tools.

### GitHub remote

- UI GitHub field appears only when coding is selected. CLI `--repo https://github.com/owner/repo`.
- Empty or anything other than that public GitHub shape hides `git_login` from the schema. Keep-folder commits still run locally.
- `git_login` / commit / push keep `GH_TOKEN` in process (HTTP extraHeader, never in the remote URL or tool result). Agents never see credentials. The factory does not open a browser. Keep-folder commits use a one-shot `git -c user.*` identity, not global git config.

### Chat UI artifacts

- Bot replies render as Markdown. Raw HTML in the answer is escaped. Fenced `html` blocks and full HTML documents become **View HTML page** on that reply (`GET /html`, CSP, no scripts). The session tape still stores the raw answer.
- PDFs a run wrote under `outputs/` appear under that bot reply (icon, filename, **Save to PDF**), not next to the prompt. `/keep` may serve those PDFs (and still `SUMMARY.md`).
- A structured `profile_update` on a reply shows **Save to board**. Confirm writes `state/profile.json`. The factory does not guess profile fields from prose.
- Each browser stores a UUID in `localStorage`. Chat history lives in `state/ui-session/<uuid>/` (`session.jsonl`, `html/`, `meta.jsonl`). Starting the server does not rotate those tapes. Peer IP, User-Agent, and language are appended to `meta.jsonl` for later analytics and are not used to look up a session.

Small and medium sessions stay one/three agents. HTML/JS/snippet prompts on those tiers pick a code-tagged drafter without a sandbox.

## [1.0.0] - 2026-09-18

First working version: a local multi-agent runtime that routes one prompt into a small, medium, or large session and runs GGUF models one at a time behind a gated tool set.

### Routing

- Router GGUF emits effort/stakes fields (`stakes`, `needs_code_exec`, `file_ops`, `web_ops`, `mail_cal`, `intent`) and never names a tier, answers the user, or calls tools.
- `mapRoute` turns those fields into `small` | `medium` | `large`: high stakes or `needs_code_exec=yes` forces large, `file_ops=3+` or `web_ops=2+` gives medium, everything else is small.
- Unsure, missing, or malformed router JSON defaults cheap (small) instead of rounding up to large.
- Heuristic fallback covers a failed router load, and `--no-model` routes without touching weights.

### Sessions and committee

- Small runs one drafter. Medium adds two checkers plus a blackboard. Large runs an executor with builders, a blackboard, and always a sandbox.
- Large uses four unique builders from the USB library when present, and falls back to the Llama 3.2 3B + Qwen 3B pair otherwise.
- Blackboard kinds are `draft`, `critique`, `debug`, `vote`, and `rules`; only the factory may post `rules`, which pins `coding-rules.md` on every large run.
- `select_vote` prefers `vote`, then `draft`, then a worker's `final` text, and never surfaces factory `rules`, sandbox `debug`, or an empty/placeholder answer as the user-facing reply.
- One answer per run, printed as a Prompt / Response / Meta block (or `--json`). Tokens are not streamed, and an empty answer is labelled as such even on a clean exit.

### Sandbox and the keep folder

- Per-`run_id` jail under `sandboxes/`, restricted to `.py` / `.html` / `.css` / `.js`. Execution is `python <file.py>` inside the jail, timed, with the host environment stripped. One exclusive lock covers write, execute, and fetch.
- `sandbox_write` belongs to builders; `executeScriptInSandbox` and `sandbox_fetch` belong to the executor. `sandbox_fetch` is loopback-only.
- Every large run gets a keep folder at `outputs/<run_id>/`.
- All file writers stay locked on a large run until a script has actually executed and the committee votes **ship** by majority. An early write returns `ship_locked`.
- On unlock the factory copies the sandbox's source files and captured stdout (`result.txt`) into the keep folder, and remaps any later write into that same folder.
- `getResultsFromSandbox` returns `not_run` until something has executed, so the committee cannot vote on output that was never produced.
- Without a ship the sandbox is wiped at teardown, so a failed build leaves nothing durable behind.

### Tools and gating

- Files (`file_tools.py`): `search_dir`, `read_file`, `write_doc`, `write_pdf`, `write_json`, `append_file`, `mkdir`. Reads from `input/` and `outputs/`, writes to `outputs/` only, paged at five pages per call.
- Web (`web_scrape.py`): `get_url`, `post_url`, `resetSession`. http/https only, with loopback, private, and link-local addresses rejected as SSRF.
- Mail and calendar (`mailAndCalendar.py`): list/search/open mail, send and reply (never delete), calendars, events, free/busy. Manager agent only — drafter on small/medium, executor on large.
- The factory removes tools an agent should not have: `file_ops=0` hides readers and writers, `web_ops=0` hides scrape tools, `mail_cal=off` hides mail, and non-large runs see no sandbox. A hidden tool call returns `unknown_tool` and the model can still finish with `final`.
- Agents never import `executor.py`, `logger.py`, `models.py`, `google.py`, or `microsoft.py`; the runtime injects `agent_id` rather than trusting a model-supplied one.

### Files, paths, and safety

- `ALLOWED_PATHS` is `input/` plus `outputs/`; `BLOCKED_PATHS` always wins and covers repo source, `.env`, model directories, logs, `createdIndex`, OAuth token files, `sandboxes/`, and `state/`.
- Files that exist on disk but are absent from `createdIndex` cannot be overwritten, so agents cannot clobber user originals or patch this repo through file tools.
- Created files are tracked in `state/createdIndex.json`, which agents cannot read.
- Writes reject empty content and placeholder bodies.

### Models

- `models.json` pins role → repo/file/revision, all Q4_K_M GGUF.
- One model resident at a time via mmap, with a RAM check of file size × 1.2 plus a 2GB reserve before loading.
- Resolve order is USB (`MODELS_DIR`) when the file is present and RAM allows, then the backup directory, then an optional Hugging Face download gated behind `MAYAVI_HF_DOWNLOAD=1`.
- Two download sets: a ~7GB backup laptop set and a ~26GB USB set, fetched by scripts under `downloader-scripts/` that the runtime never imports.
- `checkAndUpdateModels` can refresh pins after a large teardown only, and is skipped unless downloads are enabled.

### Mail and calendar OAuth

- Google and Microsoft backends behind one agent-facing door, chosen with `--provider`.
- Browser consent (`Allow`) instead of mailbox passwords; consent happens before worker threads start.
- Tokens are written to `state/tokens/`, which is on the blocked list.
- Outbound bodies are scanned for tokens and JWTs, and a match is denied without echoing the secret.

### Logging

- One binary audit file per local calendar day under `state/logs/`.
- Every exported function logs once on return (`ok` or `fail`), including factory steps, tools, and route mapping. Spawn records bind `agent_name` to a GGUF filename.
- Transcripts, file bodies, mail bodies, and tokens are never stored.
- A failed log write only warns on small/medium runs with `mail_cal=off`; large, high-stakes, or mail/calendar work fails the function rather than proceeding unlogged.

### Configuration

- `.env` at the repo root, with relative paths resolved from the repo root rather than the working directory. `.env.example` carries no secrets.
- Knobs for model directories, workspace and output roots, private state, sandbox root, Hugging Face downloads, GPU layers, and OAuth clients.

### Tests

- Pytest suite over a temp tree with no real GGUF load and no browser OAuth, covering routing defaults, vote selection, tool gating, logging, file gates, SSRF, mail policy, sandbox execute and fetch, the keep folder and ship lock, and teardown for all three tiers.
- Session tests inject a stub generator; tool tests print the call and its JSON result.
