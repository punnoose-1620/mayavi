# Project Mayavi

![Display Image](assets/displayImage.jpg)


Local multi-agent runtime that routes a user request into a **small**, **medium**, or **large** session, then runs local GGUF models one at a time with a locked-down tool set.

It is designed to run on a single machine (overnight / sequential). It does **not** keep five models in RAM. Weights come from Hugging Face as GGUF files. Inference uses llama.cpp (`llama-cpp-python`).

Release history lives in [`documentation/CHANGELOG.md`](documentation/CHANGELOG.md). The latest numbered release is **1.3.27**. See [Unreleased](documentation/CHANGELOG.md#unreleased) for changes on `main` since that release.

## Documentation

| Doc | What it is |
| --- | --- |
| [`documentation/CHANGELOG.md`](documentation/CHANGELOG.md) | Release history, newest first |
| [`documentation/Hardware Requirements.md`](documentation/Hardware%20Requirements.md) | Ubuntu/Windows floors, RAM, GPU, disk |
| [`documentation/Server Hardware.md`](documentation/Server%20Hardware.md) | Headless box cart (CPU, GPU, disks) |
| [`documentation/Multi-Phase Testing (Testing Plan).md`](documentation/Multi-Phase%20Testing%20(Testing%20Plan).md) | Multi-phase eval plan |
| [`documentation/Multi-Phase Testing (Results).md`](documentation/Multi-Phase%20Testing%20(Results).md) | Multi-phase eval results |
| [`documentation/Memory Board Continuity (Results).md`](documentation/Memory%20Board%20Continuity%20(Results).md) | Memory-board continuity results |
| [`documentation/Quality Test Results.md`](documentation/Quality%20Test%20Results.md) | Quality-test results |

## What it does

1. Normal UI and CLI chat starts with **respond-or-route**. The smallest installed eligible GGUF can answer directly; it gets no tools. Complex requests, selected notebooks, attachments, and enabled operator tools go to the factory. Malformed or echoed responses also hand off.
2. The host classifies handoffs for `small` | `medium` | `large` worker workflows and limits them to CPU GGUFs with more parameters than the responder. The operator’s **coding** flag (CLI `--code` / UI checkbox) selects the sequential coding committee. High stakes without that flag selects the review committee. Operator **web** (`--web` / UI checkbox) is the only live-search switch; it does not pick a committee and does not jump the job to medium.
3. A **factory** (`executor.py`) creates agents, optional blackboard, optional sandbox, and (if requested) mail/calendar OAuth. If operator web is on, it searches first (CSE, then SerpAPI, then ScraperAPI) and pins a page digest. File tools are **gated** from the router counts (`file_ops=0` hides writers/readers). Live web tools are **gated by the operator Web control**, not by `web_ops`.
4. Workers prefer a direct `{"final": "..."}`. They only get a file or mail tool if the router counted that family. Live URL tools exist only when the operator marked **web**.
5. The CLI prints **one** user-facing answer (Prompt / Response / Meta). Tokens are not streamed. On medium/large, that answer comes from blackboard `vote` then `draft`. Factory `rules`, sandbox `debug`, and bare `ship` / `reject` / `saved` / `shipped` pointers are never the answer. After a large run ships, the answer is a summary of the keep folder; artifacts land in `outputs/<YYYY-MM-DD>_<intent-slug>/`. If they do not ship, the factory says so (and lists jail files / stdout when it has them) instead of the word `saved`. If the model only emits `final`, the script copies it onto the board.
6. A daily binary **audit log** records who spawned and which exported functions ran. It does not store transcripts, file bodies, mail bodies, or tokens.

## Career Search

Open **Career** from chat or visit `/career`. Save your background in **Profile**, then save the roles, locations, level, and sources you want to search. Career Search requires MongoDB, a local GGUF, and Chromium (`python -m pip install "playwright>=1.48"` then `python -m playwright install chromium`). The existing chat **Job application** checkbox still accepts a pasted description.

The first search looks back 28 days; completed source scopes keep their own cutoff. When Work in Finland or Work in Sweden is configured, Mayavi queries those boards directly and screens and prepares relevant postings before running general web search. The direct and web phases have separate cutoffs, and a web search failure doesn't remove direct results. Active board listings with no publication date can still be shown. Comma-separated lists of countries are searched separately; a location such as `Gothenburg, Sweden` stays together. Without configured sources, Mayavi tries official portals and then company career pages.

Role interests are search hints, not exact title filters. Mayavi reads the employer’s posting in its original language and adds it to **Found** only if the responsibilities match one of those interests. Each new result shows why it was included and a separate, advisory profile fit. Mayavi does not widen to other countries or roles just to fill a quota. Existing saved postings are unchanged.

Use **Stop Discovery** during a running search to cancel it. Jobs already saved stay available, and a stopped run does not advance search cutoffs.

Job cards show the discovery domain and the application domain separately. Mayavi follows public redirects and explicit Apply links during preparation; if it cannot identify a destination, the card says so. Use **Rebuild** to resolve application destinations on older jobs. Job preparation uses the saved profile to generate PDFs and advisory match details. Each status loads in 25-job pages, but its filter button shows the total across all pages. When totals are unavailable, the summary above the cards still shows how many are visible.

### Prepare and apply

1. **Review the documents.** Generated résumés, cover letters, and match prose go through two local editing rounds: **Unslop** cuts boilerplate, then **Humanizer** smooths the wording. The résumé and cover letter still have to pass the claim check before Career Search saves them. If advisory match details can’t be parsed, the checked PDFs are still available. Use **Rebuild** to regenerate existing drafts.
2. **Answer the questions.** Mayavi reads the visible required and optional questions from the rendered employer form during preparation. On an older card, **Check application questions** fetches them without regenerating documents. Save draft answers and return later if needed. Required answers must be present before **Apply**; optional questions can be left blank.
3. **Apply or record a manual submission.** Playwright Chromium can type verified values into recognized fields on employer sites beyond Lever. If filling the form reveals more questions, Mayavi stops before submitting so you can answer them. Login walls, CAPTCHAs, and forms Mayavi cannot verify need manual completion. Submit on the employer’s website, then choose **Mark as Applied** to record the date in Mayavi without sending another application. LinkedIn is not integrated.

Career data is shared across devices whose saved profiles have the same normalized email and phone. This uses Mayavi’s trusted-household device model. Saved answers are kept with the Career plan as additional profile information.

For hosted **Teamtailor** and **Workday** applications, install the optional desktop Chromium companion: open `chrome://extensions` (or `edge://extensions`), enable Developer mode, and choose **Load unpacked** → `browser/career-autofill`. On a prepared job, choose **Download autofill file** and **Open posting**. Open the employer’s application form (on Workday, sign in and choose **Apply Manually**). In **Mayavi Career Autofill** in the browser toolbar, load the file and use **Fill current step** or **Attach résumé**. The companion checks that you are on the matching job, leaves prefilled values unchanged, and fills only fields it recognizes from the profile or explicit answers. You handle any remaining fields, site login, and final submission; the browser companion does not update the job to Applied. If the site’s uploader doesn’t accept autofill, use the résumé PDF from the job card. The downloaded file contains personal information and the résumé; delete it when finished.

Run one Mayavi server process for a given Career Search database. Searches, question checks, rebuilds, and applications run in a durable queue; queued work resumes on restart, but interrupted submissions are not replayed. Mayavi only submits a verifiable form to the same employer site and needs a fresh confirmation to move the job to **Applied** automatically. If the result of an earlier attempt is uncertain, check the posting before retrying or marking it as applied. Rebuild keeps the previous documents until new ones are ready.

If an application site temporarily refuses a request before submission, Mayavi shows the job under **Failed** and keeps working on other jobs. There is no automatic retry. After the first explicit bot rejection, you can click **Apply** again; after the second, the card switches to **Apply on Website**, which opens the employer’s application instead of starting another automated attempt. If the site supplied a `Retry-After` time, Mayavi honors it on eligible retries. For a login wall, use the employer’s site. Expand **Manual application details** to see saved profile values, the reviewed cover letter, and known questions and answers. Unanswered questions are marked rather than guessed. The Teamtailor and Workday desktop companion is still available for manual handoffs.

## Expenses

Open **Expenses** from the chat header or visit `/expenses`. The page uses this Mayavi host's existing MongoDB expense records and includes its pending offline ledger entries. **All Expenses** shows the newest 25 at a time; **Monthly Expenses** and **Annual Expenses** group by the server's local calendar. The overview includes the entire ledger, with average and median per purchase, active month, or active year for the selected view. Loans don't count toward spending, and currencies stay separate. If MongoDB is unavailable, the page labels local-only values as incomplete.

**Added** shows original files and their upload dates. The server assigns a unique filename and stores the unchanged bytes under `MAYAVI_DATA_DIR/expenses-uploads` (`runtime/state/expenses-uploads` by default). OCR and expense extraction run in the background when the shared model is free. While a receipt is processing, Added shows the current stage, model or OCR engine, and elapsed time. Pending work and drafts survive a restart.

Open a ready receipt to preview its draft. Use **Re-build** to process the same original with correction notes, or **Sync to DB** to confirm the draft and add it to MongoDB. Until then, it is not counted in the ledger or statistics. If processing fails, use **Retry** on the saved receipt. Originals and drafts stay on disk; MongoDB stores the confirmed entry and filename, not the image. Expenses don't write to chat history.

**Retry** and **Re-build** become available again when a receipt model fits the server's available RAM. New uploads are saved immediately and wait in the queue until a model fits. You can still review drafts and sync approved entries while those controls are disabled. **Start Search** on the Career page also waits for enough RAM for a search model.

For a dummy-data-only preview, run `python scripts/preview_expenses.py` and open [Expenses on localhost](http://127.0.0.1:8767/expenses). Its uploads are stored separately under `runtime/state/expenses-preview-uploads` (override with `--uploads-dir`) and aren't processed.

## Tiers

The router never outputs `small` / `medium` / `large`. Mapping is:

| Condition | Tier / shape |
| --- | --- |
| Operator **coding** is on | **large** sequential coding committee (even if stakes are high) |
| else `stakes` is `high` | **large** review committee (builders + executor) |
| else `file_ops` is `3+` | **medium** |
| else | **small** |

`mail_cal` does not pick the tier. Coding tasks force `mail_cal` to `off`. The router does not emit `needs_code_exec`; that flag is set from the operator coding control. The operator **web** checkbox / `--web` is the only way to run live search (CSE, then SerpAPI, then ScraperAPI, then DuckDuckGo HTML if the network is up). It does **not** jump a job to medium. `web_ops` from the router is forced to `0` unless that control is on.

These tiers describe factory work, not which model answers first. A complex request can need a larger drafter without needing a committee. Handoff does not enable web, account access, or sandbox execution by itself.

| Tier | Agents | Blackboard | Sandbox | Typical use |
| --- | --- | --- | --- | --- |
| Small | 1 drafter (code-tagged GGUF when the prompt is HTML/JS/snippet work) | no | no | cheap Q&A, light file/web, a flashy HTML page (untested unless Coding is on) |
| Medium | drafter + 2 checkers | yes + durable thread | no | more file/web work, review |
| Large (coding) | sequential committee (manager, coder, tester, critique, evaluator; documenter after commit) | sectioned board | **always** | operator marked coding |
| Large (review) | executor + builders | blackboard ship vote | **no** | high stakes, not coding |

Large **coding** always creates a sandbox and a keep folder, and injects `src/coding/rules.md`. Phase 0 is planning only. Then each round is coder → tester → critique → evaluator → manager → vote. ≥4/5 yes commits; push every 5 commits if a valid GitHub URL was given. Tester executes; coder writes. `use` tags choose the worker model for each role; 7B backups are available when the primary models do not fit.

Large **review** (high stakes, coding off) uses the older committee: builders and the executor write `write_doc` / PDF / JSON into the keep folder. No sandbox, no git tools. A majority blackboard **ship** vote records that the keep folder shipped.

Without the operator **coding** flag, a snippet request still gets the code in the answer and a note that it is not tested. A request to run, test, or use the sandbox says that is unavailable until Coding / `--code` is selected.

## Requirements

Machine-by-machine floors (Ubuntu vs Windows, headless vs desktop, named NVIDIA and Ryzen SKUs) are in [`documentation/Hardware Requirements.md`](documentation/Hardware%20Requirements.md). A sample headless cart is in [`documentation/Server Hardware.md`](documentation/Server%20Hardware.md).

- Python 3.11+
- Enough disk for GGUFs (~12GB backup set, or ~45GB full USB set on a 64GB stick)
- Enough RAM to load **one** GGUF at a time (file size × 1.2, plus a 2GB reserve)
- Hugging Face account + **Read** token (needed for gated Llama/Gemma)
- Optional: Vulkan for the resident chat responder. `N_GPU_LAYERS` still controls the existing CUDA path outside normal chat handoffs.

Install with the setup script for your platform. It checks the Python version, creates `.venv`, installs both requirement files, copies `.env.example` to `.env` if you have no `.env` yet, and prints what to edit. It does **not** download models.

```powershell
.\scripts\install.ps1
```

```bash
./scripts/install.sh
```

Or do it by hand:

```powershell
python -m pip install -r requirements.txt -r requirements-inference.txt
```

## Quick start

```powershell
copy .env.example .env
# edit .env: HF_TOKEN, BACKUP_MODELS_DIR=models, folders as needed
```

Download the public backup set into `models/`:

```powershell
python src/downloader-scripts/download_models_local.py --path models
```

Smoke-test the factory without loading weights:

```powershell
python main.py --no-model "How do I fix this issue on my electric scooter?"
python -m pytest
```

`--no-model` and `pytest` use **stubs**. To verify the real chat responder with 60 queries (30 tuning and 30 held-out), run `python scripts/benchmark_respond_or_route.py --cpu`. Omit `--cpu` to measure the configured backend. The benchmark scores decisions and answers, reports echoes and timing, and does not execute tools. Run the same script with `--split worker` to test a real larger CPU handoff and a single file read in a temporary workspace.

The USB GGUF stick can also run a **standalone chat** (one model, no committee) from [`usb-chat/`](usb-chat/README.md):

```powershell
.\usb-chat\setup.bat
.\usb-chat\chat.bat
```

Run for real (loads the router GGUF, then workers as needed):

```powershell
python main.py "hi"
python main.py "Summarize the files in the runtime/input folder"
python main.py --thread thr_abc123def4 "tweak the third bullet"
python app.py
```

`python app.py` serves Mayavi on port **9001**. Open `http://127.0.0.1:9001/` on the server or use its LAN address from another device. Double-click `run-id10t.bat` to start it and open the browser. The chat and profile switch to a compact layout on phone-sized viewports. Use [the dedicated Expenses page](#expenses) for receipts.

The dropdown lists that device's durable notebooks (`thr_…`) from medium and large runs. Skill checkboxes come from `GET /skills`. Each skill is a module in `src/skills/` and shares `src/skills/host.py` (local model, the signed-in profile, saved files). A **Career-ops** checkbox scores a pasted job with the local model. A **Humanizer** checkbox rewrites a pasted resume, cover letter, or other formal text once. It turns on when a `humanizer` checkout sits beside Mayavi (or `MAYAVI_HUMANIZER_ROOT` points at one). Career-ops cover letters get that same pass before the claim check. The host keeps the previous text when a name, date, or number disappears. A **Planner** checkbox plans from a brief and an optional research folder. The browser uploads file bytes (the host never opens a client path). Sources live in `runtime/outputs/<device>/planner/<slug>/`. The chat shows a folder chip (name and file count) instead of listing every source; clicking it opens a popup with Open and Save to PDF. `plan.md` stays the View / Download artifact. Reply on a model card inserts a nested pointer (Model/You, first lines, folder, time) instead of quoting the whole answer; click it to jump to that message. Workers read filenames only, rewrite `plan.md` each turn, and the host writes `plan.pdf` when the prompt includes `/finalize`. Include `/rename-notebook` (or `\\rename-notebook`) with a selected notebook to have the larger model rename it from the plan, the original brief, and any hint about what the name should reflect. Clicking an older planner reply selects that notebook. **Web** can stay on with Planner: `search_web` (15 searches this prompt) plus `browse_url` on pack/brief seed URLs (one resident Chromium, hop 0 then 10 same-site clicks). Search hits cannot start a dive. Visits live in that pack's `visits.json`. Follow-up recrawl is 2 hops and 2 retries. Net down turns Planner orange; the brief and pack still work. Patent relevance is not a checkbox: include `/patent-relevance` or `\\patent-relevance` in the prompt. Paste one JSON object (`patent_id`, `title`, `client`, `features`, `products` with name/company/url). The local GGUF returns JSON only (`strong` / `plausible` / `weak` / `unrelated` plus short rationales). No sibling checkout is required; the skill lives in `src/skills/patent_relevance.py`. On a coding run, each committee role can call `ui_guide` when a `ui-ux-pro-max-skill` checkout sits beside Mayavi (or `MAYAVI_UI_UX_ROOT` points at one). The host runs that repo's local search and returns a plain-CSS brief. No cloud model is called. The coder and the critique can call `code_graph` when a `graphify` checkout sits beside Mayavi (or `MAYAVI_GRAPHIFY_ROOT` points at one) and the Graphify package is installed. The host maps the sandbox's Python and JavaScript locally and returns a short answer. Docs, images, and video are not read. A URL is checked by the career-ops Node scripts first. The words `scan`, `tracker`, and `cover` are the other commands. No cloud language model is called. A **Web** checkbox sits left of **Coding**. Web is disabled when `GET /web-status` reports no network or no search keys (the JSON never includes keys). When **Coding** is on, a GitHub URL field appears (`https://github.com/owner/repo` only). Empty or invalid URLs hide git tools. Bot replies render as Markdown (raw HTML in the text is escaped). Fenced `html` blocks and full HTML documents get a **View HTML page** button on that reply (new tab, CSP, no scripts). PDFs the run wrote appear under that reply (icon, filename, **Save to PDF**). If the worker emitted a structured `profile_update`, that reply gets **Save to board**. Each client is keyed by a hashed LAN MAC when the server can see it (stable across Wi-Fi reconnects on this SSID), otherwise by an HttpOnly cookie / UUID. History hydrates from Atlas `logs` when `MAYAVI_MONGO_URI` is set (else `runtime/state/ui-session/<device>/session.jsonl`). Job PDFs use the `documents` collection; profile email is required. Notebooks sit in `threads/` under that folder. Other programs call `POST /agent-turns` with `device`, `agent`, and `user` (optional `system`, `web`, `coding`) to continue a named workbook (`agent_<slug>.json`) instead of a new chat. One-shot completions (no factory) are `POST /v1/chat/completions` — see [Open completions](#open-completions). Related earlier turns on `/turns` are retrieved by the host from a Chroma index (`runtime/state/chroma/`) and pinned as a short pack. Extra clients can call the same slice over MCP: `python src/mcp_server.py` (`list_notebooks`, `get_notebook`, `search_memory`, `read_log_span`; every tool needs `device`). Starting the server does not wipe those tapes. Peer IP, User-Agent, and language are appended to `meta.jsonl` in that folder for later analytics; they are not used to look up a session. `python app.py --no-model` uses the same stubs as the CLI.

Double-clickable live checks (open a cmd window, show Prompt / Response / Meta, pause):

- `tests\run_hi.bat`
- `tests\run_resume.bat` — expects resumes under `runtime/input/` (or wherever `MAYAVI_WORKSPACE` points)
- `tests\run_scooter.bat`

The CLI does **not** stream tokens. After the run finishes you get:

```text
---------- Prompt ----------
hi
---------- Response ----------
...model answer...
---------- Meta ----------
ok=True level=small stakes=low mail_cal=off run_id=run_...
```

If the model produced no `final`/vote/draft, Response is `(empty — the model produced no user-facing answer)` even when the process exits 0.

## Memory index

Chat turns, professional profiles, job PDFs, audit rows, notebooks, and expenses use Atlas when `MAYAVI_MONGO_URI` is set. If Atlas is unreachable, the host queues those writes under `runtime/state/offline/` (original timestamps kept) and syncs them when the 6-hour probe or the next task reconnects. jsonl / profile.json are not dual-written while Atlas is up. The header Net/DB dots come from `GET /health`. The local Chroma dir stays on disk. `runtime/state/chroma/` is a **local** PersistentClient (no Chroma Cloud). On UI start the host opens that dir, reindexes `session.jsonl` tapes, and indexes new chat/skill turns. On `/turns` and `/agent-turns` it retrieves a short pack (with timestamps) and pins it; the model does not query Chroma. `--no-model` uses a hash embedder so MiniLM is not downloaded.

Extra clients can call the same slice over stdio MCP (`python src/mcp_server.py`, or `PYTHONPATH=src python -m mcp --packs web,profile`). Memory tools are always on (`list_notebooks`, `get_notebook`, `search_memory`, `read_log_span`). `--packs` may add `web`, `profile`, `files.read`, and `files.write`. Every tool requires `device`. Sandbox, board, mail, calendar, and git stay factory-only. Factory workers bind the same capability packs from `src/mcp/` in-process. They still emit `{"tool":…}`; they do not speak MCP. Coding committee roles and round order stay host-owned (`src/coding/`). Job and profile HTML selectors still walk `career.py` (prompts live in `static_prompts.py`).

## Configuration

Copy `.env.example` to `.env`. **Never put secrets in `.env.example`.** `.env` is gitignored. The app loads it from the repo root.

For receipt photos, see [Expenses OCR setup](models/UnlimitedOcr/README.txt). On CPU-only hosts, install Tesseract instead of downloading the CUDA checkpoint. Typed expenses do not require OCR.

| Variable | Purpose |
| --- | --- |
| `HF_TOKEN` | Hugging Face **Read** token. Required for gated Llama/Gemma downloads. Never logged. |
| `MODELS_DIR` | Primary/USB GGUF library (14B coder + planners). Optional until the USB set exists. If that folder has `models.json`, the factory uses it. |
| `BACKUP_MODELS_DIR` | SSD copies (4B responder + 7B worker backups). Point this at `models` for the local backup download. |
| `MAYAVI_VULKAN_SERVER` | Optional path to a Vulkan-enabled `llama-server` executable for normal chat. |
| `MAYAVI_OCR_DIR` | Optional host path to the complete Baidu Unlimited-OCR checkpoint. |
| `MAYAVI_RECEIPT_OCR_LANGUAGE` | Tesseract language code(s) for receipts, such as `eng+swe`. Default `eng`; the corresponding language packs must be installed. |
| `MAYAVI_WORKSPACE` | **Input** root agents may **read** (`runtime/input/` by default). |
| `MAYAVI_OUTPUTS` | **Output** root for **writes** (`runtime/outputs/` by default). |
| `MAYAVI_CAREER_OPS_ROOT` | Optional path to a career-ops checkout. When unset, Mayavi looks for a sibling folder named `career-ops`. `CAREER_OPS_ROOT` is also accepted. |
| `MAYAVI_UI_UX_ROOT` | Optional path to a ui-ux-pro-max-skill checkout. When unset, Mayavi looks for a sibling folder named `ui-ux-pro-max-skill`. |
| `MAYAVI_GRAPHIFY_ROOT` | Optional path to a graphify checkout. When unset, Mayavi looks for a sibling folder named `graphify`. |
| `MAYAVI_HUMANIZER_ROOT` | Optional path to a humanizer checkout. When unset, Mayavi looks for a sibling folder named `humanizer`. |
| `MAYAVI_HF_DOWNLOAD` | `1` to allow resolve/update to download from Hugging Face into `BACKUP_MODELS_DIR`. Default `0`. |
| `MAYAVI_VERIFY_MODEL_HASH` | `1` to sha256 every GGUF on load and pin the digest in `models.json`. Default `0`, because re-hashing multi-GB weights on every load is slow; downloads are hashed either way, and loads always check the recorded file size. |
| `N_GPU_LAYERS` | llama.cpp GPU offload. `auto` (default) uses GPU only if driver, device, GPU wheel, and dedicated VRAM beat this GGUF, and only for the working agents — the router always stays on CPU. `0` = CPU everywhere. A positive integer forces that many layers for every role, router included. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` / `GOOGLE_LOGIN_HINT` | Gmail + Calendar OAuth (browser Allow). |
| `SERPAPI_API_KEY` / `SCRAPERAPI_API_KEY` | Web search backends. Keys never logged. |
| `GOOGLE_CLOUD_API_KEY` / `GOOGLE_CSE_ID` | Google Custom Search JSON. Used first when both are set; then SerpAPI; then ScraperAPI; then DuckDuckGo HTML (no key). Keys never logged. |
| `MS_CLIENT_ID` / `MS_TENANT` / `MS_LOGIN_HINT` | Microsoft Graph mail + calendar OAuth. |
| `MAYAVI_DEBUG_TOKEN` | Shared secret for `POST /logs`. Required; an empty value keeps the door closed (503). Pass it as `token` in the JSON body or `Authorization: Bearer`. Never logged. |
| `MAYAVI_COMPLETIONS_TOKEN` | Shared secret for `POST /v1/chat/completions`. Required; an empty value keeps the door closed (503). Pass it as `Authorization: Bearer` or body `token`. Never logged. Caller IP and User-Agent go to `runtime/state/completions.jsonl`. |
| `MAYAVI_MONGO_URI` | Optional Atlas / MongoDB connection string. When set, profiles, chat history, job PDFs, audit, and notebooks use Atlas. Empty or a failed connect queues writes locally until Atlas is back. Never logged. |
| `MAYAVI_MONGO_DB` | MongoDB database name. Default `mayavi`. |
| `MAYAVI_DATA_DIR` | Private state (logs, tokens, createdIndex). Default `runtime/state/`. |
| `MAYAVI_SANDBOX_ROOT` | Coding-run jails. Default `runtime/sandboxes/`. |
| `GH_TOKEN` | Optional GitHub token for coding-committee `git_push` when a valid GitHub URL was given. Stays in-process; never logged or returned to an agent. |

Relative paths in `.env` are resolved from the **repo root**, not the current working directory.

## Open completions

`POST /v1/chat/completions` is a **one-shot** OpenAI-shaped door on the same server as the chat UI (`http://<host>:9001/v1/chat/completions`). It does **not** run the router, committee, tools, or notebooks. It loads one GGUF, runs the caller’s `messages`, and returns the assistant text.

This is the path to use later when a Cursor monthly quota is exhausted: send a distilled prompt here instead of the HTML chat. **Cursor-client wiring is not done yet** (custom base URL / Bearer key). Do that in a later session; the Mayavi side below is what that client will call.

How it works today:

1. The process binds `0.0.0.0` (LAN). There is no 127-only check on this path.
2. Auth is `MAYAVI_COMPLETIONS_TOKEN` in `.env` on the machine that runs `app.py`, and the same value in the client. Never commit the value (`.env` is gitignored; `.env.example` has an empty name). Send `Authorization: Bearer <token>` or JSON `token`. Unset token → 503. Bad token → 401.
3. Peer IP and User-Agent are appended to `runtime/state/completions.jsonl`. The secret is never logged.
4. `model` optionally selects an installed GGUF by filename (see `GET /models`), filename without `.gguf`, manifest role, or Hugging Face repository ID. An unknown or uninstalled selection returns 404; Mayavi never substitutes another model for an exact filename. Omit `model` to use the **largest installed GGUF that fits available RAM** (`file × 1.2 + 2 GB` for a cold load). A compatible model already loaded doesn't need to pass the cold-load RAM check again.
5. Only `"shared-model": true` keeps the selected model loaded for the next call. Missing, `false`, or any non-boolean value unloads the model used by the call, including after a generation error. A matching model with enough context is reused; a different model or a larger context replaces it. Every call starts with fresh context.
6. API completions, normal chat, and quick replies share one model slot. An API request can wait for an in-progress quick reply; otherwise an active model task or insufficient RAM returns 409 `busy`. A warm model can still be replaced by normal chat.
7. `max_tokens` is the generation cap (context grows with it, up to 32k). `stream: true` is SSE; `stream: false` is JSON. Failures are non-200 plain text.

A local 8B/9B with a 32k window is a short prompt, not a full Cursor repo. When you wire the client later, send a distilled question, not the whole workspace.

## Folders

| Folder | Role |
| --- | --- |
| `src/` | Python runtime (`app.py` / `main.py` stay at the repo root). |
| `scripts/` | `install.ps1` / `install.sh`. |
| `documentation/` | Changelog, hardware notes, server cart, eval plans and results. |
| `runtime/input/` | Allowed **read** root. Put source documents here. |
| `runtime/outputs/` | Allowed **write** root. `write_doc` / `write_pdf` / `write_json` / `append_file` / `mkdir` only write here. |
| `runtime/outputs/<YYYY-MM-DD>_<intent>/` | Keep folder for one large run. After ship: sandbox files, `result.txt`, and factory `SUMMARY.md`. |
| `runtime/outputs/<device>/planner/<slug>/` | Planner pack: source files, `task.json`, `visits.json`, `plan.md`, and `plan.pdf` after `/finalize`. |
| `runtime/state/` | Logs, OAuth token files, session JSON, `createdIndex.json`, Chroma. Blocked. |
| `runtime/sandboxes/` | Per-`run_id` jail. Blocked from file tools; sandbox APIs only. |
| `models/` | GGUF files. On `BLOCKED_PATHS` (agents cannot `read_file` weights). |
| `ui/` | Chat HTML. |
| `assets/` | Icons and images. |

Writes aimed at `runtime/input/` or anywhere else are denied.

## CLI

```text
python main.py PROMPT
python main.py --web PROMPT
python main.py --code --web PROMPT
python main.py --career-ops "menu"
python main.py --humanizer "menu"
python main.py --skill patent_relevance "menu"
python main.py --code --repo https://github.com/owner/repo PROMPT
python main.py --no-model PROMPT
python main.py --json PROMPT
python main.py --provider google PROMPT
python main.py --provider microsoft PROMPT
```

| Flag | Meaning |
| --- | --- |
| `--code` | Run the sequential coding committee. Without this flag the router never maps a job to that loop. |
| `--career-ops` | Host-owned career-ops path. The local GGUF scores and writes. Node scripts only check a URL or scan portals. A cover letter is rewritten once when the humanizer checkout is present. |
| `--humanizer` | Host-owned humanizer path. One local rewrite of pasted formal text. Same as `--skill humanizer`. |
| `--skill patent_relevance` | Host-owned patent–product relevance path. Paste patent JSON + candidate products; the local GGUF returns skeptical relevance scores (JSON only). Not a chat checkbox: in the UI or CLI prompt, include `/patent-relevance` or `\\patent-relevance` (any case). |
| `--web` | Factory live search (CSE → SerpAPI → ScraperAPI). The only way workers get `search_web` / `get_url`. Does not pick the coding committee and does not jump the job to medium. Coding + web searches first, then pins a digest for the committee. |
| `--repo URL` | Coding only. `https://github.com/owner/repo` enables git tools; empty or invalid hides them. Local keep commits still happen. |
| `--no-model` | Heuristic routing + stub replies. Does not load GGUFs. Use this before weights exist. |
| `--json` | Print the full run record instead of the Prompt/Response block. |
| `--provider` | Prefer Google or Microsoft when `mail_cal` is not `off`. |

Stdout is the labeled Prompt / Response / Meta block (or JSON). Exit code 0 means the **session** finished, not that the answer is non-empty.

If `--no-model` is omitted and the router GGUF cannot load, routing falls back to the heuristic and workers still try to load models when their turn comes.

The download scripts **do not** load `.env`. Export `HF_TOKEN` in the shell, or pass `--login`.

## Models

The `models.json` catalog lists **Q4_K_M GGUFs**. Models with **3 billion parameters or fewer** are no longer selected or downloaded; existing files are left untouched. For custom entries without a parameter count in the filename, set `parameters_b` in the manifest. On a stale USB manifest, retired slots fall back to the repo catalog. Factory workers load one model at a time; the independent Vulkan responder can stay resident alongside them.

### Warm Radeon responder

Put a Vulkan-enabled llama.cpp `llama-server` on the host (source build option: `-DGGML_VULKAN=ON`) and set `MAYAVI_VULKAN_SERVER` in `.env` to its executable path. Install the AMD Vulkan driver and make `vulkaninfo` (`vulkan-tools` on Ubuntu) available on `PATH`. Mayavi matches a discrete Radeon from `vulkaninfo --summary` to `llama-server --list-devices` and requires free VRAM of at least `1.2 × GGUF bytes + 512 MiB` (about 3.3 GiB for the 4B model). It uses CPU if the build, GPU, VRAM, or server is unavailable; an integrated Radeon is not treated as dedicated VRAM.

The first eligible chat starts the responder. It stays warm across turns, including CPU handoffs if RAM permits. The host can reclaim it if a worker won't fit. Routed work does not offload onto the Radeon. This setting does not change Expenses OCR or the shared OpenAI endpoint.

### Backup / laptop set (~12GB)

`src/downloader-scripts/download_models_local.py`

| Role | Model | File |
| --- | --- | --- |
| router | Qwen3 **4B** Instruct 2507 | `Qwen3-4B-Instruct-2507-Q4_K_M.gguf` |
| coding roles | Qwen2.5 Coder **7B** Instruct | `qwen2.5-coder-7b-instruct-q4_k_m.gguf` |
| planning and language roles | Qwen2.5 **7B** Instruct | `Qwen2.5-7B-Instruct-Q4_K_M.gguf` |

All three are public.

### Full / USB set (~45GB, 64GB stick)

`src/downloader-scripts/download_models_usb.py` writes `models.json` on the stick when it finishes. The factory reads that file when `MODELS_DIR` points at the USB. Roles have a closed `use` list (`route`, `code`, `plan`, `language`, plus committee tags `manage` / `test` / `critique` / `evaluate` / `document`). Coding large runs pick a RAM-safe `code` model (14B if it fits, else 7B). Medium planning uses the `plan` models. Language prompts (translate / resume / rewrite) use `language`. Leave the leftover space for later image weights.

| Role | Model | Use | Approx |
| --- | --- | --- | --- |
| router | Qwen3 **4B** Instruct 2507 | respond, route, evaluate, test | 2.5GB |
| executor | Qwen2.5 Coder **14B** Instruct | code | 9.0GB |
| builder_coder | Qwen2.5 Coder **7B** Instruct | code | 4.7GB |
| builder_deepseek | DeepSeek Coder **6.7B** Instruct | code | 4.1GB |
| builder_yi | Yi-Coder **9B** Chat | code | 5.3GB |
| builder_qwen | Qwen3 **14B** Instruct | plan, manage, document, language | 9.0GB |
| builder_llama | Llama **3.1 8B** Instruct | plan, language, document, critique, manage | 4.9GB |
| builder_gemma | Gemma 2 **9B** Instruct | plan, critique | 5.8GB |

Gated for this set: **Llama 3.1 8B** and **Gemma 2 9B**.

After a **large** teardown only, `checkAndUpdateModels` can refresh pins from Hugging Face. It is skipped unless `MAYAVI_HF_DOWNLOAD=1`.

## Gated models (Hugging Face)

Use a **Read** token from the same account that accepts the licenses. Log in, then open the original model pages and use **Agree and access repository**:

- [meta-llama/Llama-3.1-8B-Instruct](https://huggingface.co/meta-llama/Llama-3.1-8B-Instruct)
- [google/gemma-2-9b-it](https://huggingface.co/google/gemma-2-9b-it)

Do **not** use Write, Inference, CI/CD, or Full access tokens for this project.

## Tools agents can see

Agents never import `executor.py`, `logger.py`, `models.py`, `google_backend.py`, or `microsoft.py`. The runtime injects `agent_id`; models must not pass their own id.

The worker system prompt tells them to **answer directly** unless the user asked for a file, a live URL, mail/calendar, or sandbox code. The factory also **removes tools they should not have**:

| Router field | Tools exposed |
| --- | --- |
| `file_ops` is `0` | No `search_dir` / `read_file` / `write_doc` / `write_pdf` / `write_json` / `append_file` / `mkdir` |
| Operator **web** is off | No `search_web` / `get_url` / `post_url` / `resetSession` (even on medium/large, even if the prompt has URLs) |
| Operator **web** is on | Factory live-search pass, plus those scrape tools |
| `mail_cal` is `off` | No mail/calendar tools |
| not coding | No sandbox tools |
| coding before the ship vote | No durable writers; the sandbox is the only place to build |
| coding without a valid GitHub URL | No `git_login` |

A model that still calls a hidden tool gets `unknown_tool` and can finish with `{"final": "..."}`. That is why a greeting must not invoke `write_doc`. A writer called too early on a **coding** run gets `ship_locked`.

**Files** (`file_tools.py`): `search_dir`, `read_file`, `write_doc`, `write_pdf`, `write_json`, `append_file`, `mkdir` (only if `file_ops` ≠ `0`).

- Reads: `runtime/input/` and `runtime/outputs/` (allowed roots).
- Writes: `outputs/` only. On a **coding** run they are locked until the ship vote, then remapped into that run's keep folder. On a **review** run they go to the keep folder immediately.
- Original files that exist on disk but are not in `createdIndex` cannot be overwritten.
- Created files are tracked in `runtime/state/createdIndex.json` (agents cannot read that index).
- Reads/writes are paged (max 5 pages per call).

**Web** (`web_scrape.py`, backends in `search.py`, factory pipeline in `web_research.py`): `search_web`, `get_url`, `post_url`, `resetSession` only if the operator marked **Web** / `--web`. Medium and large jobs do not get scrape tools from a router `web_ops` count.

- The factory asks the small router GGUF for a query, calls `search.webSearch` (CSE if `GOOGLE_CLOUD_API_KEY` + `GOOGLE_CSE_ID`, else SerpAPI, else ScraperAPI, else DuckDuckGo HTML), picks up to three result URLs, and `get_url`s pages 1–2 of each. A larger worker then answers from that digest in chunks. Medium/review/coding runs pin the digest on the blackboard instead.
- Agent `search_web` uses the same `search.webSearch` backends and returns `{title, url, snippet}` rows. Do not scrape `google.com/search`. HTML search uses DuckDuckGo’s HTML page (HTTP GET, Chromium only if that page is empty or blocked). Optional Chromium: `pip install playwright` and `playwright install chromium`. Planner with Web bound uses capped `search_web` / `browse_url` instead of `get_url`; the factory live-search pass is skipped so the worker owns the 15 searches.
- http/https only on fetches. Loopback, private, and link-local IPs are rejected (SSRF).
- No captcha solving, no contacts, no places lookups. The public tool name stays `search_web`.

**Mail / calendar** (`mailAndCalendar.py`): list/search/open mail, send/reply (no delete), calendars, events, free/busy.

- `mail_cal`: `off` | `read` | `write`.
- Only the manager agent: small/medium = drafter; coding large = manager role; review large = executor.
- Outbound bodies are scanned for tokens/JWTs; matches are denied without echoing the secret.
- OAuth is browser **Allow**, not mailbox password. Tokens stay on blocked paths.

**Committee** (`blackboard.py`, used by `runtime.py` / `executor.py`, medium/large): `viewSessionDetails`, blackboard send/view.

Allowed blackboard kinds: `draft`, `critique`, `debug`, `vote`, `rules`, `memory`. Only the factory may post `rules` (coding-rules pin on coding runs) and `memory` (a context card from a durable thread). `select_vote` uses `vote`, then `draft`, then worker `final` text. It never returns `rules`, `debug`, `memory`, or pointer words (`saved` / `shipped` / `ship` / `reject`).

Medium and large runs also write a **thread** under `runtime/state/threads/` (`thr_…`, title from `intent`). Pass `--thread thr_…` on the next command to attach it: a mapped-small prompt is raised to medium; a thread that already shipped artifacts also unlocks `read_file` / `search_dir` so follow-ups can inspect the keep folder. Small without `--thread` never creates or reads a thread. The live committee board is still unique per run and is dropped at teardown.

**Sandbox** (`runtime.py`, coding only): `openSandbox`, `sandbox_read`, `sandbox_write` (coder), `executeScriptInSandbox` / `sandbox_fetch` (tester), `getResultsFromSandbox`. Review runs do not get these tools.

Sandbox v1: `.py` / `.html` / `.css` / `.js` only. Execute is `python <file.py>` under the sandbox root, timed, host env stripped. One exclusive lock covers write, execute, and fetch. HTML/CSS/JS are written as UI, not run as a GUI. `getResultsFromSandbox` returns `not_run` until a script has actually executed, so a committee cannot vote on output that was never produced. Full rules: `src/coding/rules.md`.

### Keep vs wipe on a large run

The factory makes `outputs/<YYYY-MM-DD>_<intent-slug>/` at the start of every large run. On a **coding** run, durable writers stay shut until a **≥4/5** vote; the coder uses `sandbox_write` and the tester executes; then the factory copies the sandbox into the keep folder and records a local git commit (push only if a valid GitHub URL was given). On a **review** run, builders and the executor write `write_doc` / PDF / JSON straight into that keep folder; there is no jail. `write_doc` may use type `md` the same way as `txt`. On a coding run that does not ship, the sandbox is wiped at teardown and nothing durable survives — the user answer is a factory note that they did not ship (plus any jail file names and captured stdout), never the pointer word `saved`. The UI links **view complete summary** to `GET /keep?dir=<keep-folder>&file=SUMMARY.md` (outputs only).

## Path policy

`ALLOWED_PATHS`: `runtime/input/` and `runtime/outputs/`.

`BLOCKED_PATHS` always wins: repo source, `.env`, model dirs, logs, createdIndex, `file_tools.py`, `logger.py`, OAuth token files, `runtime/sandboxes/`, `runtime/state/`. Agents cannot patch this repo through file tools.

## Logging

`logger.py` writes one binary file per local calendar day under `runtime/state/logs/` (`YYYY-MM-DD.mayavi.log`).
The chat UI keeps a separate prompt/answer tape per device in `runtime/state/ui-session/<device>/` (not the audit log). `meta.jsonl` in that folder is an analytics sidecar (time, device id, socket IP, User-Agent, language, path).

Every exported function logs once on return (`ok` or `fail`): factory, tools, and the route mapping step. Spawn records bind `agent_name` → GGUF filename. Summaries are short; bodies and tokens are never stored.

If a log write fails: warn and continue only on small/medium with `mail_cal=off`. Large, high stakes, or mail/calendar access fail the function instead of going unlogged.

## Module map

| File | Role |
| --- | --- |
| `main.py` | CLI (puts `src/` on `sys.path`) |
| `app.py` | Chat UI (`127.0.0.1:8765`, `--host 0.0.0.0` for LAN) |
| `src/tenant.py` | LAN MAC / cookie device key |
| `src/memory.py` | Chroma index + host retrieval pack |
| `src/static_prompts.py` | Chat / web / job / profile / review system prompts |
| `src/mcp/` | Capability packs + stdio server (`src/mcp_server.py` is the entry) |
| `src/sandbox/` | Jail create / read / write / exec |
| `src/coding/` | Sequential coding committee, roster, prompts, `rules.md` |
| `ui/index.html` | Chat page served by `app.py` |
| `src/router.py` | Router prompt, parse, `mapRoute`, heuristic fallback |
| `src/executor.py` | Factory: agents, worker threads, sandbox, session, OAuth connect, run lifecycle |
| `src/committee.py` | Shim → `coding/board.py` |
| `src/git_tools.py` | Keep-folder git login/commit/push; `GH_TOKEN` stays in-process |
| `src/blackboard.py` | Live committee board + durable notebooks (`runtime/state/ui-session/<device>/threads/` in the UI; `runtime/state/threads/` on the CLI) |
| `src/runtime.py` | Session details + blackboard wrappers (sandbox re-exported from `sandbox/`) |
| `src/file_tools.py` | Public file API |
| `src/web_scrape.py` | HTTP GET/POST + `search_web` |
| `src/search.py` | Private CSE / SerpAPI / ScraperAPI backend for `search_web` and the operator Web control |
| `src/web_research.py` | Factory live-search pipeline (query → search → fetch → digest). Agents never import this. |
| `src/mailAndCalendar.py` | Agent-facing mail/calendar door |
| `src/google_backend.py` / `src/microsoft.py` | Private OAuth backends (the Google file **cannot** be named `google.py`: it would shadow Google's own `google` package) |
| `src/models.py` | Resolve / RAM check / load / generate / pin refresh |
| `src/gpu-check.py` | Factory-only GPU decision per role (driver, device, wheel, dedicated VRAM) |
| `models.json` | Role → repo/file/revision |
| `src/logger.py` | Spawn + event audit log |
| `src/database.py` | Host-only Atlas helpers (`audit` / `logs` / `documents` / `profiles` / `notebooks` / `expenses`). Id/range CRUD, `getByKey` / `updateByKey`, `getEntryByFilter` (sorted by `time`), optional `omit` so history can skip PDF bytes. Agents never import this. |
| `src/persist.py` | Host wiring for those collections (connect, profile email join, chat turns, job PDFs, audit). Offline queue + flush. Bound from `app.py`. Agents never import this. |
| `src/persist_notebooks.py` | Notebook collection wrappers used by the host blackboard. Agents never import this. |
| `src/persist_expenses.py` | Expense collection wrappers (`getExpensesFromTo`, `getCategoryExpenses`, `addExpense`, `addLentEntry`, `updateLentEntry`). Agents never import this. |
| `src/expense.py` | Host expenses turn: optional OCR, then GGUF extract. Agents never import this. |
| `src/planner.py` | Host planner pack, filename jail, OCR ingest, `plan.md` / host `plan.pdf`. Agents never import this. |
| `src/planner_web.py` | Planner `search_web` / `browse_url` caps, seeds, hops, recrawl, `visits.json`. Agents never import this. |
| `src/chromium.py` | One resident Playwright Chromium for planner browse and DuckDuckGo HTML fallback. Agents never import this. |
| `src/unlimited_ocr.py` | Load/infer/unload Baidu Unlimited-OCR from `models/UnlimitedOcr/`. |
| `src/bill_image.py` | Decode HEIC/JPEG/WebP, perspective crop, B&W. |
| `src/server_id.py` | Physical host id (machine-id, OS, hostname, user). |
| `src/health.py` | Net/Atlas flags, 6-hour probe, `GET /health`. Agents never import this. |
| `src/config.py` | Paths, env, allowed/blocked lists |
| `src/store.py` | Private run registry |
| `src/profile.py` | Durable operator profile board (`runtime/state/profile.json`). Agents never import this. |
| `src/formatter.py` | Chat-answer Markdown HTML, pretty-printed JSON code blocks, and sandboxed HTML pages. Agents never import this. |
| `src/coding/rules.md` | Injected on every coding committee run |
| `documentation/Hardware Requirements.md` | Ubuntu/Windows, headless vs desktop, named NVIDIA and Ryzen SKUs |
| `documentation/Server Hardware.md` | Headless box cart (CPU, GPU, disks) |
| `documentation/CHANGELOG.md` | Hand-written release history and unreleased changes (never updated automatically). |
| `documentation/Multi-Phase Testing (Testing Plan).md` | Multi-phase eval plan |
| `documentation/Multi-Phase Testing (Results).md` | Multi-phase eval results |
| `documentation/Memory Board Continuity (Results).md` | Memory-board continuity results |
| `documentation/Quality Test Results.md` | Quality-test results |
| `scripts/install.ps1` / `scripts/install.sh` | Setup only: venv, both requirement files, `.env`. No models, no secrets |
| `src/downloader-scripts/` | HF GGUF fetchers (not imported by the runtime) |
| `usb-chat/` | Standalone USB GGUF chat (not the committee). Copy onto the stick; see [`usb-chat/README.md`](usb-chat/README.md) |

## Mail and calendar (optional)

**Google in the chat UI:** Enable the Gmail and Google Calendar APIs and create a **Web application** OAuth client. Register `https://your-mayavi-host/auth/google/callback` as an authorized redirect URI and set that exact URL as `MAYAVI_GOOGLE_OAUTH_REDIRECT_URI` in Mayavi’s `.env`, alongside the Web client’s `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. Open Mayavi at that same HTTPS origin. It only has to be reachable from your browser; an HTTP loopback origin also works for local development. If the Google consent screen uses External Testing, add your account as a test user. Google generally expires those refresh tokens after seven days.

Select **Gmail** or **Calendar** and send your prompt. When consent is needed, **Authorize Google** opens a new tab. Return to Mayavi after consent: the original tab resumes the prompt without taking up a model slot while you sign in. Cancel to recover the draft. The Google token stays on the server, under `runtime/state/tokens/` by default, and the Web grant is tied to the browser session that authorized it.

An ordinary chat run can also discover that it needs a Google service partway through. On the assistant’s message, select the requested service, authorize it if needed, and click **Continue**. This resumes the same run without sending a new prompt. Mayavi saves the checkpoint and exact model identity on the server, so you can return in the same browser days later, even after a restart. No model or inference slot is held while paused. If the original model cannot be loaded, the checkpoint stays paused. This does not apply to Coding, Planner, or the dedicated Career and Expenses workers.

**Command line:** A Google **Desktop app** client can still use the localhost OAuth flow with `--provider google`. Use a Microsoft public client for `--provider microsoft`. Neither flow needs a mailbox password. A server with no Web callback configured can still use an existing matching Desktop token in chat but will not launch a browser on the server.

If `mail_cal` is `off`, connect is skipped.

## Tests

```powershell
python -m pytest
```

Pytest uses a temp tree (no real GGUF load, no browser OAuth, and a throwaway copy of `models.json` so pin writes never touch the tracked manifest). It covers routing defaults, vote selection, tool gating, page windows, the createdIndex write gate, per-type appends, path escapes, the binary log format and its hard-fail policy, SSRF including redirect hops, mail policy, sandbox bind/lock/execute/fetch, the large-run keep folder and ship lock, model pins, the GPU decision per role, CLI error text, and small/medium/large teardown.

Those 136 tests are **not** a live chat log. Session tests inject `stub_generate` (they echo `intent`). Other tests print the tool call and JSON result. For a real model answer, use `python main.py "..."` or the `.bat` scripts above.

Live bats live under `tests/` (gitignored with the rest of that folder). They call `main.py` with unbuffered output.

Career tests use `mongomock` by default. To run them against a real local MongoDB, set `MAYAVI_TEST_LOCAL_MONGO` to its loopback URI (for example `mongodb://127.0.0.1:27017`) and run `python -m pytest tests/test_career_search.py`. The tests use disposable databases. Set `MAYAVI_TEST_CAREER_MODEL=1` to also run the multilingual screening smoke test with an installed GGUF.

### Live scenario suite

`pytest` proves the parts work alone. `tests/live/` proves the factory does a real job: real prompts, real GGUFs, real files, real refusals. It is not collected by pytest, because a large scenario can run over an hour.

```powershell
python tests\live\runner.py --list        # 22 scenarios and a time budget
python tests\live\runner.py --matrix      # feature -> scenario coverage map
python tests\live\runner.py --dry-run     # stage fixtures, report blockers, load nothing
python tests\live\runner.py --tier small
python tests\live\runner.py --id large_receipt_pipeline
```

Every check is graded either `contract` (a runtime guarantee — a failure is a bug) or `quality` (what the local model produced). The runner exits non-zero only on `contract` failures unless you pass `--strict`, and each run writes `outputs/live/<timestamp>/report.md`.

Scenarios cover the three tiers end to end, including a resume retargeted to a job description, a cover letter written from a live portfolio URL, and a Swedish-receipt-to-CSV pipeline built by the coding committee. `tests/live/README.md` explains the prerequisites, the mail/calendar opt-in, and why the receipts task is shaped around the sandbox's no-network, no-pip limits. Start with `tests\run_live_smoke.bat`, which uses stub replies and finishes in seconds.

## License

MIT. Third-party model licenses still apply (Apache-2.0 Qwen/Mistral, Llama community license, Gemma terms). Accept those on Hugging Face before downloading gated weights.
