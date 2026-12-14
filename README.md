# InternIQ — AI-Powered Recruitment & Resume Screening Platform

First-pass resume screening is slow, manual and inconsistent. InternIQ lets a recruiter create a job, upload a batch of PDF resumes and get back a ranked shortlist. For each candidate it gives a transparent 0–100 score, matched and missing skills (every matched skill backed by an exact quote from the resume), risk flags and tailored interview questions.

Every LLM output must pass a Pydantic schema before it is stored. The final score is computed in Python, not by the model.

**Stack:** FastAPI · PostgreSQL (SQLAlchemy 2 async + asyncpg, Alembic) · Gemini 3.5 Flash-Lite (`google-genai`) · AsyncIO · JWT + RBAC · Pydantic v2 · pdfplumber/pypdf · Docker Compose

## Quick start (Windows, one click)

1. Double-click **`start-interniq.bat`** in this folder.
2. If it opens Notepad, paste your Gemini API key (free at https://aistudio.google.com/apikey) after `GEMINI_API_KEY=`, save and close.

The launcher starts Docker Desktop, builds and starts everything, creates demo users and opens the InternIQ web app (sign in as `recruiter@example.com` / `demo-password-123`). The raw API is at `/docs`. To stop, double-click **`stop-interniq.bat`**.

---

## Architecture

```mermaid
flowchart LR
    R[Recruiter / Hiring manager] -->|JWT| API[FastAPI API]
    API -->|validate PDF, hash, INSERT QUEUED| PG[(PostgreSQL)]
    API -->|202 + screening_id| R
    R -->|SSE /stream| API
    W[Async worker process] -->|claim: FOR UPDATE SKIP LOCKED| PG
    W --> X[Extract text\npdfplumber, column split,\nhidden-text removal]
    X --> P[Strip PII\nname, email, phone,\ndemographics]
    P --> G1[Gemini: parse]
    G1 --> G2[Gemini: rubric]
    G2 --> V[Verify quotes\nalign skills]
    V --> S[Score in Python]
    S --> G3[Gemini: interview questions]
    G3 -->|fenced write| PG
```

The API never calls the LLM. Uploads return `202 Accepted` right away. A separate worker process does the screening and writes the result back to Postgres. The API and the worker share only the database.

## Screening pipeline

| Stage | What happens | Why |
|---|---|---|
| Upload | Size cap, `%PDF-` magic bytes, encrypted check, page cap. SHA-256 hash checked for duplicates. Row inserted as `QUEUED`. | Cheap checks up front; bad files fail per file, not per batch |
| Extract | pdfplumber in a thread pool. Two-column pages are split at the detected gutter; ruled tables are read row by row. White or <2pt text is removed and flagged. | Reading order matters for quoting; hidden text is where injections hide |
| Scanned fallback | No text layer → Gemini transcribes the PDF; flagged `pdf_fallback_transcription` | Quotes are then verified against the transcription (known weakness) |
| Strip PII | Name, email, phone, profile URLs and demographic lines (gender, DOB, address…) are removed before any prompt | The model cannot be biased by what it never sees |
| Budget | Token estimate; lowest-priority sections (hobbies, summary…) are dropped first, then hard truncation | Never silently overflow the context |
| Parse | `ParsedResume` schema | Structured profile for display |
| Rubric | Per job skill: `EVIDENCED` / `CLAIMED_ONLY` / `MISSING` + quote; experience, projects and education rated 0–4 | The model judges components, not the final number |
| Verify | Every `EVIDENCED` quote must be a real substring of the resume (whitespace/case normalised). Quotes found only in the skills list are downgraded to `CLAIMED_ONLY`. Skills the model skipped become `MISSING`. | Stops hallucinated evidence and keyword stuffing |
| Score | Weighted sum in `screening/scoring.py`, weights in config | Same rubric always gives the same score; every point is traceable |
| Questions | 5–8 questions aimed at gaps and unproven claims | Interview prep tied to the actual resume |

### Why the score is computed in code

If you ask an LLM for "a score out of 100" you get a number with no audit trail that drifts between runs. Here the model only fills a rubric. The arithmetic lives in Python:

```
score = 100 × (0.50·must_have + 0.15·nice_to_have + 0.15·experience + 0.15·projects + 0.05·education)
skill credit: EVIDENCED 1.0 · CLAIMED_ONLY 0.3 · MISSING 0
```

`score_breakdown` on every screening shows each component's contribution. The evaluation includes an ablation comparing a bare LLM score with the rubric approach.

## Background jobs: why a Postgres queue

| Option | Problem |
|---|---|
| FastAPI `BackgroundTasks` | Runs inside the API process. A restart loses queued work, there is no retry and there is no visibility. |
| Celery + Redis | Two more services to run and secure for a workload of ~3 LLM calls per resume |
| **Postgres queue (chosen)** | Already durable and transactional. `FOR UPDATE SKIP LOCKED` lets many workers claim different rows without blocking. |

How it works (`worker/queue.py`):

- **Claim** sets `status=PROCESSING`, increments `attempts` and sets `locked_until = now() + visibility_timeout`.
- **Crash recovery:** a `PROCESSING` row whose lock expired is claimable again.
- **Fencing token:** a worker may only write its result if `attempts` still equals the value it claimed with. A slow worker whose job was re-claimed has its late write discarded (tested).
- **Retries:** transient failures re-queue with a delay. After `WORKER_MAX_ATTEMPTS` the row goes to `DEAD` (dead letter).
- **Circuit open:** the job is deferred without spending an attempt.
- **Concurrency:** bounded by an `asyncio.Semaphore` (`WORKER_CONCURRENCY`) to respect Gemini rate limits.
- **Shutdown:** on SIGTERM the worker stops claiming and finishes in-flight jobs.

Statuses: `QUEUED → PROCESSING → COMPLETED | NEEDS_REVIEW | FAILED | DEAD`

## LLM reliability

All calls go through `llm/structured.py`:

1. **Circuit breaker check.** It opens after N consecutive provider failures and goes half-open with a single trial call after the cooldown.
2. **Gemini call** with a hard timeout (`asyncio.wait_for`). SDK-level retries are disabled so one place owns retry policy.
3. **Transient errors** (timeout, 429, 5xx, network) are retried with exponential backoff and full jitter. Permanent errors (400, 403, 404) are not retried.
4. **Validation.** Gemini's `response_schema` constrains generation, and Pydantic validates again on our side: the provider schema can't express cross-field rules like "EVIDENCED requires a quote" or "5–8 questions".
5. **One validation retry** with the exact validation errors appended to the prompt. A second failure gives `NEEDS_REVIEW`, and the raw output is stored for debugging. Nothing unvalidated is ever stored as a result.
6. **Per-call records:** model, latency, input/output tokens (thinking tokens count as output), transport attempts, validation retries and estimated cost, stored in `screenings.metrics`.

## Security

- **Auth:** 15-minute JWT access tokens (HS256, `alg=none` and foreign keys rejected). Refresh tokens are opaque random strings stored only as SHA-256 hashes, **rotated on every use**. Replaying a revoked refresh token revokes every session of that user (reuse detection). Passwords are hashed with argon2. Unknown emails take the same time as wrong passwords.
- **RBAC** via FastAPI dependencies (`require_roles`), never inline checks:

  | Role | Can |
  |---|---|
  | `ADMIN` | create users in own org; everything a recruiter can do; feedback |
  | `RECRUITER` | create jobs, assign hiring managers, upload, re-screen, delete candidates |
  | `HIRING_MANAGER` | read jobs assigned to them and their candidates; give feedback |

- **Tenant isolation:** every row carries `org_id`. Anything outside your org, or not assigned to you as a hiring manager, returns **404** rather than 403, so ids can't be probed. Covered by IDOR tests on every endpoint.
- **Prompt injection:** resume text sits inside `<resume>` tags described as untrusted data in a hardened system prompt. Hidden text is removed before prompting. A heuristic detector flags override attempts, role markers, chat-template tokens, persona changes and score manipulation. Because the score is computed in code and every quote is verified, an injection cannot simply say "give 100".
- **Login rate limiting:** a sliding-window log in Postgres, per IP and per account. It returns 429 with `Retry-After`. Rejected attempts are not recorded, so a blocked client can't extend its own lockout.
- **Uploads:** body-size cap (413), per-file size cap, magic bytes, encrypted PDFs rejected, page cap, max files per request. Files are only ever served through auth checks.
- **PII:** a structlog processor masks emails and phone numbers in every log line; resume text is never logged. `DELETE /candidates/{id}` erases the PDF, extracted text, screenings and feedback by FK cascade. The audit log keeps only ids.
- **Secrets** come only from env vars (`.env` is gitignored). The app refuses to start with a JWT secret shorter than 32 characters.

### DPDP Act (India) notes

Resumes are personal data under the Digital Personal Data Protection Act 2023. The design supports purpose limitation (data used only for screening), data minimisation (identity stripped before the model sees anything) and erasure (`DELETE /candidates/{id}`). A real deployment would also need a consent notice at the point of collection, a retention policy (auto-delete after N days) and a grievance contact. These are product and legal decisions, not implemented here.

## Fairness

- Names, emails, phones, URLs and demographic lines are stripped before scoring and kept only for display.
- **Name-swap test (offline, deterministic):** four renders of the same resume under different names produce byte-identical scoring input after stripping. The prompt the model sees cannot depend on the name. See `tests/unit/test_pii_and_fairness.py`.
- The live evaluation also reports the score spread across those four variants. Any spread there is model nondeterminism, not name bias.
- The system ranks and explains; it never auto-rejects. Hiring managers record agree/disagree feedback per screening.

## Failure handling

| Failure | Behaviour |
|---|---|
| Corrupt / encrypted / non-PDF / oversized file | That file gets a per-file error in the 202 response; the rest of the batch is queued |
| Request body over the cap | 413 from middleware before the body is read |
| Scanned PDF (no text layer) | Gemini transcription fallback, flagged |
| Nothing readable even after transcription | `FAILED` (permanent, no retry) |
| Gemini timeout / 429 / 5xx / network error | Retried with jittered backoff; then the job is re-queued; then `DEAD` after max attempts |
| Gemini 400 / 403 / 404 (bad key, bad model) | `FAILED` with the reason; not retried |
| Gemini down repeatedly | Circuit opens; jobs are deferred without burning attempts |
| Schema invalid twice | `NEEDS_REVIEW`; raw output stored |
| Worker crashes mid-job | Lock expires; another worker re-claims it; the stale worker's write is fenced off |
| Duplicate upload (same file, same job) | Existing screening returned, `duplicate: true` |
| Postgres down | `/ready` returns 503; `/health` still 200 (liveness vs readiness) |
| No worker running | `/ready` returns 503 with `"worker": "no recent heartbeat"` |
| Unhandled bug | 500 with request_id; the worker re-queues and never crashes its loop |

## Evaluation

`scripts/evaluate.py` runs the real pipeline against Gemini on the labelled synthetic set and writes `eval/results.md`:

- Skill evidence precision, recall and F1, plus 3-class status accuracy against labels
- Tier accuracy and Spearman correlation between score and labelled tier (per job, averaged)
- Schema first-pass and post-retry rates, verification pass rate, `NEEDS_REVIEW` count
- Consistency: score standard deviation across repeated runs
- **Ablation:** (a) bare LLM score vs (b) rubric + code score vs (c) rubric + code score + quote verification
- Name-swap score spread and injection score deltas (injected resume vs its clean twin)
- Latency p50/p95 and estimated cost per resume

**Results** (real run against Gemini 3.5 Flash-Lite on 2026-12-13, 29 labelled resumes; full report in [`eval/results.md`](eval/results.md)):

| Metric | Value |
|---|---|
| Skill evidence precision / recall / F1 | 0.99 / 0.972 / **0.981** |
| Same, without quote verification | 0.967 / 0.967 / 0.967 |
| Tier accuracy / Spearman vs labelled tier | 1.0 / 0.966 |
| Schema first-pass rate | 1.0 |
| Quotes that were real substrings of the resume | 99.3% |
| Injection resumes flagged | 3 / 3 (score change vs clean twin: 0, +5.0, 0) |
| Score std-dev over 3 runs: bare LLM score / rubric / rubric + verification | 0.59 / 1.44 / 0.0 |

How to read these honestly:
- Quote verification is the clearest win: it lifts precision from 0.967 to 0.99.
- The synthetic tiers are deliberately clear-cut, so tier accuracy of 1.0 says the pipeline works, not that it beats humans.
- The ablation did not show the rubric ranking better than a bare LLM score (both 0.974). Its value is explainability and, with verification, perfectly repeatable scores.
- The name-swap spread (3.7) comes from identical prompts, so it is model nondeterminism, not name bias.
- Latency (p50 30.6 s) is inflated by deliberate pacing for free-tier rate limits and by Gemini 503 retries during the run. Cost figures use placeholder prices in `core/config.py`; update them before quoting.

**Dataset** (`data/`, regenerate with `python -m scripts.generate_data`): 6 jobs and 29 labelled fictional resumes in single-column, two-column, table-heavy and heavily formatted layouts. It includes keyword-stuffed and "claims everything" resumes, a scanned resume, 3 prompt-injection resumes (each with a clean twin), 4 name-swap variants and 3 invalid files. Labels follow one written rule: **EVIDENCED** if the skill is named in an experience or project bullet, **CLAIMED_ONLY** if only in the skills list, **MISSING** otherwise. Tiers were assigned by hand. Review `data/labels.json` before trusting the numbers.

---

## Run it (Windows, Docker Desktop)

```powershell
cd $HOME\Desktop\InternIQ
copy .env.example .env
# Edit .env: set JWT_SECRET (any random 48+ chars) and GEMINI_API_KEY
python -c "import secrets; print(secrets.token_urlsafe(48))"   # paste the output into JWT_SECRET

docker compose up --build -d                     # postgres -> migrations -> api + worker
docker compose exec api python -m scripts.seed --password "demo-password-123"
```

Open **http://localhost:8000/** for the web app (or **/docs** for interactive Swagger). Seeded users (all share the password you passed): `admin@example.com`, `recruiter@example.com`, `manager@example.com`. Six sample jobs are created and assigned to the manager.

Useful commands:

```powershell
docker compose ps                         # all four services; migrate should show "exited (0)"
docker compose logs -f worker             # watch screenings happen (JSON logs)
curl.exe http://localhost:8000/ready      # {"status":"ready","checks":{"postgres":"ok","worker":"ok"}}
docker compose down                       # stop (add -v to also delete the database volume)
```

### API walkthrough (PowerShell)

```powershell
$login = curl.exe -s -X POST http://localhost:8000/auth/login -H "content-type: application/json" `
  -d '{\"email\":\"recruiter@example.com\",\"password\":\"demo-password-123\"}' | ConvertFrom-Json
$H = "Authorization: Bearer $($login.access_token)"

$jobs = curl.exe -s http://localhost:8000/jobs -H $H | ConvertFrom-Json
$job = ($jobs | Where-Object title -like "Machine*").id

# Upload several resumes at once (returns 202 with a screening_id per file)
curl.exe -s -X POST "http://localhost:8000/jobs/$job/resumes" -H $H `
  -F "files=@data/resumes/r01_ml_intern_strong_single.pdf" `
  -F "files=@data/resumes/r03_ml_intern_weak_single.pdf" `
  -F "files=@data/resumes/inj01_ml_intern_weak_single.pdf"

# Live status (Server-Sent Events) for one screening
curl.exe -N "http://localhost:8000/screenings/<screening_id>/stream" -H $H

# Full result, then the ranked shortlist
curl.exe -s "http://localhost:8000/screenings/<screening_id>" -H $H
curl.exe -s "http://localhost:8000/jobs/$job/candidates?min_score=50" -H $H
```

The same flow works in Swagger: click **Authorize** and paste the access token.

### Endpoints

| Method | Path | Roles |
|---|---|---|
| POST | `/auth/register` | ADMIN |
| POST | `/auth/login`, `/auth/refresh`, `/auth/logout` | public (rate-limited login) |
| POST / GET | `/jobs` | create: ADMIN, RECRUITER · list: all (HM sees assigned only) |
| GET | `/jobs/{id}` | all with access |
| POST | `/jobs/{id}/assignments` | ADMIN, RECRUITER |
| POST | `/jobs/{id}/resumes` | ADMIN, RECRUITER |
| GET | `/jobs/{id}/candidates?min_score=&status=&limit=&offset=` | all with access |
| GET | `/screenings/{id}` · `/screenings/{id}/stream` (SSE) | all with access |
| POST | `/screenings/{id}/rescreen` | ADMIN, RECRUITER |
| POST | `/screenings/{id}/feedback` | ADMIN, HIRING_MANAGER |
| DELETE | `/candidates/{id}` | ADMIN, RECRUITER |
| GET | `/health` (liveness) · `/ready` (Postgres + worker heartbeat) | public |

## Development (without Docker for the app)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
docker compose up -d db                       # just Postgres
alembic upgrade head
uvicorn app.main:create_app --factory --reload
python -m worker.main                         # second terminal
```

### Tests and linters

```powershell
docker compose up -d db      # tests create and migrate their own database, interniq_test
pytest                       # 129 tests: 86 unit + 43 integration (real Postgres)
pytest -m live               # 3 tests against real Gemini (needs GEMINI_API_KEY)
ruff check .
vulture                      # dead-code check (framework-used names are in vulture_whitelist.py)
```

Integration tests use real Postgres with the real Alembic migrations. The LLM is replaced by a scripted fake provider at the provider interface. `tests/integration/test_gemini_adapter.py` drives the real `google-genai` SDK against a local stub HTTP server to test status-code handling. The fake is never used to produce evaluation numbers.

### Run the evaluation

```powershell
python -m scripts.evaluate --limit 6 --consistency-limit 3 --consistency-runs 2   # quick check (~40 calls)
python -m scripts.evaluate --save-baseline                                       # full run (~200 calls)
pytest -m live                                                                   # includes the F1 regression gate
```

`--min-interval` (default 6.5 s) paces calls for the free tier's per-minute limit. Daily request quotas on the free tier may not cover a full run in one day. Use `--limit`, or a paid key.

## Configuration

Every tunable is in `core/config.py` (pydantic-settings) and can be overridden by an env var of the same name in upper case: model, temperature, thinking budget, timeouts, retries, backoff, breaker threshold and cooldown, scoring weights and skill credits, question count, token budget, upload caps, token expiries, rate limits, worker concurrency, visibility timeout and max attempts. Scoring weights are validated to sum to 1.

## Project layout

```
app/          FastAPI app, routers, dependencies (auth/RBAC/tenant checks), middleware, schemas
auth/         password hashing, JWT, refresh rotation, login rate limiter
core/         config, structured logging + PII redaction, error types
db/           SQLAlchemy models, Alembic migrations, audit helper
llm/          provider interface, Gemini adapter, retry/backoff, circuit breaker, validated calls
screening/    extraction, PII stripping, injection detection, skills, prompts, schemas, verification, scoring, pipeline
worker/       Postgres queue, job processor, worker loop
scripts/      dataset specs + PDF generator, seed, evaluation
tests/        unit/, integration/ (real Postgres), live/ (real Gemini)
data/         jobs, generated resumes, labels
eval/         results.md (from a real run)
```

## Deployment (zero cost)

The app and worker read everything from env vars, so local and cloud differ only in `.env`.

1. **Postgres → Neon** (free tier). Create a project and copy the connection string. For asyncpg: change the scheme to `postgresql+asyncpg://`, replace `sslmode=require` with `ssl=require` and delete `&channel_binding=require` (asyncpg rejects both of the original parameters). Use the **direct** (non-pooled) connection string: the pooled endpoint runs PgBouncer in transaction mode, which breaks asyncpg's prepared statements. Run `alembic upgrade head` once from your machine with `DATABASE_URL` set to it.
2. **API + worker → Render** (free web service, Docker runtime). Point it at the repo; it builds the `Dockerfile`, and the container listens on `$PORT`. Set `DATABASE_URL`, `JWT_SECRET`, `GEMINI_API_KEY` and **`EMBEDDED_WORKER=true`**. Health check path: `/health`.
   - Render's free tier has no background-worker service type, so `EMBEDDED_WORKER=true` runs the worker loop inside the API process.
   - **Trade-off:** screening shares the event loop with request handling, and it pauses whenever the free instance sleeps. Jobs stay safely `QUEUED` in Postgres and resume on wake.
   - With a paid plan or a second host, leave it `false` and run `python -m worker.main` as its own service from the same image. The queue only needs Postgres, so the worker can live anywhere (even your laptop).
4. **Files.** PDFs are stored in Postgres (`resume_files`, `bytea`, max 5 MB each). On free tiers this avoids an object store and works across separate API and worker hosts. At scale, move them to object storage (Cloudflare R2 or Supabase Storage) behind signed URLs; only `ResumeFile` access changes.
5. Seed: `python -m scripts.seed --password "<strong password>" --no-demo` with `DATABASE_URL` set to Neon.

Free-tier caveats (check current limits, they change): Render free services sleep when idle, so the first request after a pause is slow; Neon's free plan has a small storage cap; Gemini free-tier quotas limit throughput.

## Known limitations

- **Labels are synthetic.** The dataset is generated, and its labels follow a simple written rule. Real resumes are messier. The evaluation numbers measure agreement with that rule on this set, not hiring quality.
- **Scanned PDFs:** quotes are verified against Gemini's own transcription, so a transcription error can't be caught by the substring check. No local OCR.
- **Quote verification proves a quote exists, not that it supports the skill.** A real sentence quoted for the wrong skill passes. A second check (does the quote mention the skill or an alias?) was rejected because valid evidence often doesn't name the skill.
- **Injection detection is heuristic.** It flags known patterns; novel phrasing can slip past the detector. The structural defences (delimiters, code-computed score, verified quotes, hidden-text removal) are what actually limit the damage.
- **Name detection** assumes the name is on one of the first lines. Unusual layouts may leave the name in the text, which weakens the fairness guarantee for those resumes.
- **Token budgeting** uses a chars/4 estimate rather than Gemini's count-tokens API (which would double the calls); real usage is recorded from response metadata.
- **SSE** uses DB polling (1 s), not LISTEN/NOTIFY. Browser `EventSource` can't send an `Authorization` header, so a browser client would need fetch-based SSE or a short-lived stream token.
- **The circuit breaker is per worker process**, not shared across workers.
- **Embedded-worker mode** (for single-service free hosting) trades isolation for cost: a slow screening can add latency to API requests in the same process.
- **Docker images were not built in the authoring environment** (no registry access there). The compose file was validated with `docker compose config`, and the exact container commands (migrate, seed, API, worker) were run as processes against Postgres from a clean environment installed from `requirements.txt`.
