# Timeless Hacker News EPUB Anthology — Implementation Plan

## 1. Overview

This project builds a lean, resumable Python CLI pipeline (`hn-anthology`) that discovers, filters, fetches, synthesizes, clusters, and compiles the ~50 most timeless Hacker News discussions from a configurable date window into a Send-to-Kindle-compatible `.epub` anthology.

### Key Properties
- **Resumable by design:** Every pipeline stage persists to a local SQLite database (`data/hn_anthology.db`), allowing interrupted runs to resume without re-fetching or re-paying, and allowing EPUB styling/layout iteration via `--rebuild-epub` at zero API cost.
- **Pilot-friendly:** Passing `--limit 5` automatically scopes Stage 1 discovery to the most recent 2 calendar months and caps candidates to 40, keeping pilot runs fast (< 1 minute) and inexpensive (~$0.20).
- **Transparent fallbacks:** Paywalled articles, PDFs, videos, GitHub repos, and extraction failures automatically fall back to **HN-Thread-Only Synthesis** and are clearly labeled in both SQLite and the rendered EPUB.
- **Strict Kindle compatibility:** Every `.xhtml`, `.opf`, `.ncx`, and `.xml` file inside the compiled `.epub` ZIP is validated with a strict non-recovering XML parser, and the stylesheet contains zero hardcoded `color` or `background` properties so Kindle dark mode and sepia mode work natively.

---

## 2. Repository & Package Layout

Target Python version: **Python 3.12+** (verified running on Windows 11 with Python 3.14.4 and `uv`).

```text
l:\files\code\hn-compilation\
├── pyproject.toml                  # uv-managed project, dependencies, ruff/mypy/pytest config
├── mise.toml                       # Updated [tasks.check] wired to ruff, mypy, pytest
├── .gitignore                      # Extended with Python, uv, SQLite, data/, *.epub ignores
├── .env                            # Local secret (GEMINI_API_KEY) — NEVER read/log/commit
├── PLAN.md                         # This document
├── DECISIONS.md                    # Architectural & engineering decision log
├── src/
│   └── hn_anthology/
│       ├── __init__.py             # Package version (__version__ = "0.1.0")
│       ├── __main__.py             # Entrypoint for `python -m hn_anthology`
│       ├── cli.py                  # argparse CLI, pipeline orchestrator, cost guardrail
│       ├── models.py               # Pydantic schemas, domain dataclasses, pricing constants
│       ├── db.py                   # SQLite DDL, WAL connection, typed stage repositories
│       ├── algolia.py              # Monthly-sliced Algolia API client, URL normalization, dedupe
│       ├── fetcher.py              # Async article extractor (trafilatura) + Firebase comment tree
│       ├── llm.py                  # google-genai client, prompts, retries, cost calculation
│       └── epub.py                 # ebooklib compiler, e-ink CSS, strict XHTML/ZIP validator
└── tests/
    ├── conftest.py                 # Shared tmp DB, fixture loaders, mock clients
    ├── fixtures/
    │   ├── algolia_stories.json
    │   ├── algolia_ask_hn.json
    │   ├── firebase_items.json
    │   ├── article_good.html
    │   ├── article_paywall.html
    │   └── llm_responses.json
    ├── test_algolia.py
    ├── test_fetcher.py
    ├── test_db.py
    ├── test_llm.py
    ├── test_epub.py
    └── test_pipeline_e2e.py
```

### Dependencies (`pyproject.toml`)
- **Runtime:**
  - `google-genai>=1.10.0` (official Google Gen AI SDK)
  - `httpx>=0.28.0` (async + sync HTTP client)
  - `trafilatura>=2.0.0` (main-content HTML article extractor)
  - `ebooklib>=0.18` (pure Python EPUB3/EPUB2 builder)
  - `lxml>=5.3.0` (strict XML/XHTML validation; also used by `trafilatura`/`ebooklib`)
  - `pydantic>=2.10.0` (structured LLM schemas & data validation)
  - `python-dotenv>=1.0.1` (load `.env` into `os.environ` without overriding existing env vars)
- **Dev (`[dependency-groups] dev`):**
  - `pytest>=8.3.0`
  - `pytest-asyncio>=0.25.0`
  - `ruff>=0.9.0`
  - `mypy>=1.14.0`
  - `lxml-stubs>=0.5.1`
- **Console script:**
  - `[project.scripts]` -> `hn-anthology = "hn_anthology.cli:main"`
- **Build backend:** `hatchling` (or `uv_build`), pointing to `src/hn_anthology`.
- **Tooling configuration in `pyproject.toml`:**
  - `ruff`: `line-length = 100`, `target-version = "py312"`, lint rules `["E", "F", "I", "UP", "B", "SIM"]`.
  - `mypy`: `python_version = "3.12"`, `strict = true`, `ignore_missing_imports = true` ONLY via module-specific overrides for untyped third-party libraries (`ebooklib.*`, `trafilatura.*`) — never blanket `# type: ignore` in source code.
  - `pytest`: `asyncio_mode = "auto"`, `testpaths = ["tests"]`.
- **`mise.toml` check task:**
  ```toml
  [tasks.check]
  description = "Run full lint, format check, typecheck, and test suite"
  run = "uv run ruff check . && uv run ruff format --check . && uv run mypy src tests && uv run pytest"
  ```
  (On Windows PowerShell when running manually without `mise`, run each command separated by `;` checking `$LASTEXITCODE`.)

---

## 3. CLI Interface & Execution Flow

### Invocation
```powershell
uv run hn-anthology [OPTIONS]
# or
uv run python -m hn_anthology [OPTIONS]
```

### Flags
| Flag | Type | Default | Description |
|---|---|---|---|
| `--start` | `YYYY-MM-DD` | 12 months before `--end` (UTC) | Inclusive start date of HN discovery window. |
| `--end` | `YYYY-MM-DD` | Today (UTC) | Inclusive end date of HN discovery window. |
| `--limit` | `int` | `50` | Target number of anthology entries. Values `<= 10` activate pilot discovery scoping. |
| `--yes`, `-y` | `bool` | `False` | Skip interactive cost confirmation prompt before Stage 3 synthesis. |
| `--output` | `Path` | `data/hn-anthology-{start}_{end}.epub` | Output `.epub` file path (parent directories created automatically). |
| `--db` | `Path` | `data/hn_anthology.db` | Local SQLite cache database path. |
| `--rebuild-epub` | `bool` | `False` | Skip Stages 1–3; load cached summarized entries for the window, reuse cached clusters (or cluster if missing), and recompile + validate the `.epub`. |
| `--recluster` | `bool` | `False` | Force re-running Stage 4 thematic clustering even if a cached cluster exists for the selected story set. |
| `--verbose`, `-v` | `bool` | `False` | Enable `DEBUG` logging to stderr (never logs API keys or `.env` values). |

### Validation Rules
- Parse `--start` and `--end` as ISO `YYYY-MM-DD` dates; fail with exit code 2 if `--start > --end`.
- Fail with exit code 2 if `--limit < 1`.
- Load `.env` via `dotenv.load_dotenv(override=False)`.
- Only require `GEMINI_API_KEY` when an uncached LLM call is actually needed (so `--rebuild-epub` on a fully cached DB works completely offline without an API key).

### End-to-End Pipeline Stages
1. **Stage 1 — Discovery & Timelessness Filtering:**
   - **1A Discovery (`algolia.py`):** Query HN Algolia API sliced by calendar month for top `story` and `ask_hn` items with `num_comments >= 40`. Normalize URLs, deduplicate, and upsert into `candidates`.
   - **1B Scoring (`llm.py`, `gemini-2.5-flash-lite`):** Score uncached candidates in batches of 20 on `timelessness_score` (1–5), `insight_density_score` (1–5), and exclusion categories. Persist to `filtered`.
   - **1C Topic Dedupe & Finalist Selection (`llm.py`, `gemini-2.5-flash`):** Take top finalists (`~80` for full run, `min(limit * 3, len(passing))` for pilot), deduplicate overlapping topics in a single LLM call, and mark the top `--limit` winners (`selected = 1`, `final_rank = 1..N`) in `filtered`.
2. **Stage 2 — Article & Comment Fetching (`fetcher.py`):**
   - For each `selected = 1` story not yet in `fetched`:
     - Classify URL & fetch/extract linked article via `httpx` + `trafilatura`, applying status, content-type, word-count, and paywall heuristics. Fall back cleanly to HN-thread-only when needed.
     - Fetch HN official Firebase comment tree (`kids[]` order) concurrently with `asyncio.Semaphore(12)`, convert HN HTML to clean text, and prune to top 18 root comments + depth `<= 3`.
   - Persist each story immediately to `fetched` so partial progress survives interruption.
3. **Stage 3 — Cost Guardrail & High-Signal Synthesis (`llm.py`, `gemini-2.5-pro`):**
   - Identify selected stories not yet in `summarized`.
   - Print estimated token counts and USD cost for the uncached batch (plus Stage 4 clustering if uncached).
   - **Confirmation behavior:**
     - If `uncached_count == 0`: skip confirmation and proceed to Stage 4.
     - Else if `--yes` is set: print estimate and proceed.
     - Else if pilot run (`--limit <= 5` and `uncached_count <= 5`): print estimate and proceed automatically.
     - Else (non-pilot with `> 5` uncached synthesis calls): prompt `Proceed with synthesis? [y/N]: `. If stdin is not a TTY, print an error instructing the user to pass `--yes` and exit with code 2.
   - Synthesize each uncached story sequentially (or with concurrency `<= 3` to stay well within Gemini Pro RPM limits; sequential or `Semaphore(3)` is ideal — use `Semaphore(3)` with retry/backoff). Validate standout quote usernames against fetched comments. Persist immediately to `summarized`.
4. **Stage 4 — Thematic Clustering (`llm.py`, `gemini-2.5-flash`):**
   - Compute `cluster_key = sha256(",".join(sorted(story_ids)) + f":{target_chapters}")`.
   - If cached in `chapters` (and not `--recluster`), load cached chapters. Otherwise run a single clustering LLM call, deterministically repair any missing/duplicate IDs, and save to `chapters` + `chapter_entries`.
5. **Stage 5 — EPUB Compilation & Validation (`epub.py`):**
   - Build EPUB with title page, nested TOC (`nav.xhtml` + `toc.ncx`), chapter opener pages, individual entry pages, and dark-mode-safe CSS.
   - Run strict ZIP + XML/XHTML + link + CSS validation on the written `.epub`. Fail loudly if any validation check fails.
   - Print final summary: output path, entry count, HN-thread-only fallback count, total actual API cost recorded for this run.

---

## 4. SQLite Schema & Resume Semantics (`db.py`)

Use `PRAGMA journal_mode=WAL;` and `PRAGMA foreign_keys=ON;` on every connection.

```sql
CREATE TABLE IF NOT EXISTS runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    start_date      TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    target_limit    INTEGER NOT NULL,
    pilot_mode      INTEGER NOT NULL,
    output_path     TEXT NOT NULL,
    total_cost_usd  REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS candidates (
    story_id        INTEGER PRIMARY KEY,
    title           TEXT NOT NULL,
    url             TEXT,
    normalized_url  TEXT,
    domain          TEXT NOT NULL,
    author          TEXT NOT NULL,
    points          INTEGER NOT NULL,
    num_comments    INTEGER NOT NULL,
    created_at_i    INTEGER NOT NULL,
    created_at_iso  TEXT NOT NULL,
    is_ask_hn       INTEGER NOT NULL DEFAULT 0,
    story_text      TEXT,
    window_key      TEXT NOT NULL,          -- "{start_date}_{end_date}"
    discovered_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_candidates_window
    ON candidates(window_key, points DESC);

CREATE TABLE IF NOT EXISTS filtered (
    story_id              INTEGER PRIMARY KEY REFERENCES candidates(story_id),
    timelessness_score    INTEGER NOT NULL,  -- 1..5
    insight_density_score INTEGER NOT NULL,  -- 1..5
    composite_score       REAL NOT NULL,     -- 0.6 * timelessness + 0.4 * insight
    excluded              INTEGER NOT NULL,  -- 0 or 1
    exclusion_reason      TEXT NOT NULL,     -- enum string or 'none'
    topic_tag             TEXT NOT NULL,
    rationale             TEXT NOT NULL,
    dedupe_group          TEXT,              -- topic cluster label from Stage 1C
    selected              INTEGER NOT NULL DEFAULT 0,
    final_rank            INTEGER,           -- 1..N for selected=1
    model_name            TEXT NOT NULL,
    scored_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_filtered_selected
    ON filtered(selected, final_rank);

CREATE TABLE IF NOT EXISTS fetched (
    story_id            INTEGER PRIMARY KEY REFERENCES candidates(story_id),
    extraction_status   TEXT NOT NULL,       -- 'ok', 'ask_hn', 'fallback_paywall', 'fallback_pdf',
                                             -- 'fallback_video', 'fallback_non_article',
                                             -- 'fallback_http_error', 'fallback_extraction_failed'
    extraction_note     TEXT,                -- Human-readable reason (e.g. 'HTTP 403 Forbidden')
    http_status         INTEGER,
    final_url           TEXT,
    article_text        TEXT,                -- Extracted article text or cleaned Ask HN prompt
    article_word_count  INTEGER NOT NULL DEFAULT 0,
    comments_json       TEXT NOT NULL,       -- Pruned comment tree JSON preserving kids[] order
    comment_count       INTEGER NOT NULL DEFAULT 0,
    fetched_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS summarized (
    story_id              INTEGER PRIMARY KEY REFERENCES candidates(story_id),
    read_original_verdict TEXT NOT NULL,     -- 'Summary Sufficient' | 'Must-Read Original'
    read_original_reason  TEXT NOT NULL,
    entry_json            TEXT NOT NULL,     -- Full serialized SynthesizedEntry JSON
    model_name            TEXT NOT NULL,
    prompt_version        TEXT NOT NULL,     -- e.g. 'v1'
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cost_usd              REAL NOT NULL DEFAULT 0.0,
    summarized_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chapters (
    cluster_key     TEXT NOT NULL,
    chapter_number  INTEGER NOT NULL,
    title           TEXT NOT NULL,
    subtitle        TEXT NOT NULL,
    model_name      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (cluster_key, chapter_number)
);

CREATE TABLE IF NOT EXISTS chapter_entries (
    cluster_key     TEXT NOT NULL,
    chapter_number  INTEGER NOT NULL,
    story_id        INTEGER NOT NULL REFERENCES candidates(story_id),
    position        INTEGER NOT NULL,
    PRIMARY KEY (cluster_key, story_id),
    FOREIGN KEY (cluster_key, chapter_number)
        REFERENCES chapters(cluster_key, chapter_number)
);
```

### Resume & Idempotency Semantics
- **Stage 1A (`candidates`):** Check if `candidates` already has rows for the current `window_key` (and `pilot_mode` count). If present, reuse cached candidates without hitting Algolia again.
- **Stage 1B (`filtered`):** Query `candidates` for `window_key` where `story_id NOT IN (SELECT story_id FROM filtered)`. Only score missing candidates.
- **Stage 1C (`selected`):** If `COUNT(*) FROM filtered WHERE selected = 1 AND story_id IN (window candidates)` already equals `min(target_limit, eligible_count)`, reuse existing selection. Otherwise reset `selected = 0, final_rank = NULL` for the window and run Stage 1C dedupe/selection.
- **Stage 2 (`fetched`):** Query selected `story_id`s where `story_id NOT IN (SELECT story_id FROM fetched)`. Fetch only missing stories and commit each one individually.
- **Stage 3 (`summarized`):** Query selected `story_id`s where `story_id NOT IN (SELECT story_id FROM summarized)`. Synthesize only missing stories and commit each one individually.
- **Stage 4 (`chapters`):** Keyed by `cluster_key` (SHA-256 of sorted selected `story_ids` + `target_chapters`). Reused automatically unless `--recluster` is passed.
- **`--rebuild-epub`:** Loads all `selected = 1` stories in the current window (or all `summarized` stories if the user didn't specify a different window) that exist in `summarized`, skips Stages 1–3, loads/computes Stage 4 chapters, and compiles + validates the `.epub`.

---

## 5. Stage 1: Discovery & Timelessness Filtering

### 5.1 Algolia Discovery (`algolia.py`)
- **Endpoint:** `https://hn.algolia.com/api/v1/search`
- **Month Slicing:** Split `[start_date, end_date]` into calendar-month intervals `[(m_start_ts, m_end_ts), ...]` in UTC.
  - **Pilot Mode (`--limit <= 10`):** Restrict slices to the most recent 2 calendar months within `[start_date, end_date]`.
- **Queries per month:**
  1. **Top Stories:** `tags=story`, `numericFilters=created_at_i>={m_start},created_at_i<={m_end},num_comments>=40`, `hitsPerPage=100`, paginate up to 3 pages (300 hits max per month), sort by `points DESC`, keep top `120` per month.
  2. **Ask HN:** `tags=ask_hn`, `numericFilters=created_at_i>={m_start},created_at_i<={m_end},num_comments>=40`, `hitsPerPage=100`, paginate 1 page (100 hits), sort by `points DESC`, keep top `25` per month.
- **Pilot Capping (`--limit <= 10`):**
  - After deduplication across the recent 1–2 months, compute `pilot_cap = min(max(limit * 8, 30), 50)` (e.g. `40` for `--limit 5`).
  - Keep top `round(pilot_cap * 0.8)` non-Ask-HN stories by `points DESC` plus top `pilot_cap - story_quota` Ask HN threads by `points DESC`.
- **URL Normalization & Deduplication:**
  - If `url` is `None` or empty (Ask HN / self-post): `is_ask_hn = True` (if `"ask_hn"` in `_tags` or title starts with `"Ask HN:"`), `domain = "news.ycombinator.com"`, `normalized_url = None`. Deduplicate strictly by `story_id`.
  - If `url` is present:
    1. Parse with `urllib.parse.urlsplit`.
    2. Lowercase `scheme` and `netloc`; strip leading `www.` from `netloc` and default ports (`:80`, `:443`).
    3. Strip fragment (`#...`).
    4. Filter query parameters: drop any key starting with `utm_` or in `{"ref", "fbclid", "gclid", "mc_cid", "mc_eid", "s", "si", "source", "share"}`. Sort remaining query params alphabetically.
    5. Strip trailing `/` from path unless path is `"/"`.
    6. Extract display `domain` = normalized `netloc`.
  - When two stories share the same `normalized_url`, keep the one with higher `points` (tie-break: higher `num_comments`, then smaller `story_id`).

### 5.2 Stage 1B: Batch Timelessness Scoring (`llm.py`)
- **Model:** `gemini-2.5-flash-lite`
- **Batch size:** 20 candidates per request (`response_mime_type="application/json"`, `response_schema=ScoringBatchResponse`).
- **Prompt Template:**
  ```text
  You are the chief editor of "Timeless Hacker News", an annual book anthology of essays,
  technical deep-dives, war stories, and Ask HN discussions that remain valuable 5+ years later.

  Evaluate each Hacker News post below on two 1-5 scales:
  1. timelessness_score (1-5): "Will a curious, thoughtful reader still care about this in 5 years?"
     - 5: Enduring principles, deep craft, timeless mental models, classic war stories, foundational engineering/science.
     - 3: Interesting insights with moderate shelf life (2-4 years).
     - 1: Ephemeral news, hype cycle, or dated announcement.
  2. insight_density_score (1-5): Density of practical, technical, or intellectual insight likely
     in the article and its Hacker News discussion.

  EXPLICIT EXCLUSIONS (set excluded=true and pick the matching exclusion_reason):
  - breaking_news: current events, politics, outages, lawsuits, security breaches without timeless lessons
  - big_tech_drama: executive drama, layoffs, antitrust gossip, social-media controversies
  - obituary: deaths, memorials, tributes
  - funding_acquisition: VC rounds, IPOs, acquisitions, valuations
  - routine_release: routine software/hardware version bumps or product launch announcements
  - show_hn_promo: lightweight product promos without deep technical substance
  - low_signal: memes, clickbait, or shallow outrage bait

  Return strict JSON matching the schema for EVERY story_id provided.

  Candidates:
  {json_array_of_story_id_title_domain_points_num_comments_is_ask_hn}
  ```
- **Output Schema (Pydantic):**
  ```python
  ExclusionReason = Literal[
      "none",
      "breaking_news",
      "big_tech_drama",
      "obituary",
      "funding_acquisition",
      "routine_release",
      "show_hn_promo",
      "low_signal",
  ]


  class CandidateScore(BaseModel):
      story_id: int
      timelessness_score: int = Field(ge=1, le=5)
      insight_density_score: int = Field(ge=1, le=5)
      excluded: bool
      exclusion_reason: ExclusionReason
      topic_tag: str = Field(max_length=60)
      rationale: str = Field(max_length=240)


  class ScoringBatchResponse(BaseModel):
      scores: list[CandidateScore]
  ```
- **Composite Score:** `composite_score = round(0.6 * timelessness_score + 0.4 * insight_density_score, 3)`.
- **Eligibility Filter:** `excluded == False AND timelessness_score >= 3 AND insight_density_score >= 3`.
  - Graceful fallback: if fewer than `--limit` candidates pass, relax threshold to `excluded == False AND timelessness_score >= 2` (sorted by `composite_score DESC, points DESC`).

### 5.3 Stage 1C: Topic Deduplication & Finalist Selection (`llm.py`)
- **Model:** `gemini-2.5-flash` (single call).
- **Input Pool:**
  - Full run (`--limit > 10`): top `min(len(passing), max(80, int(limit * 1.6)))` candidates sorted by `composite_score DESC, points DESC`.
  - Pilot run (`--limit <= 10`): top `min(len(passing), limit * 3)` candidates.
- **Prompt Template:**
  ```text
  You are finalizing the table of contents for "Timeless Hacker News".
  Below are {pool_size} high-scoring finalist posts. Some posts cover overlapping topics,
  the same tool/event, or redundant angles.

  Task:
  1. Group any posts that cover substantially the same topic or debate under a shared short `dedupe_group` label.
  2. From each overlapping group, keep ONLY the single strongest, most timeless representative.
  3. Select up to {target_limit} distinct, diverse winners ranked from 1 (best) to {target_limit}.
     Include a healthy mix of technical deep dives, craft/career essays, science/systems, and standout Ask HN threads.

  Return strict JSON matching the schema. Every selected story_id must come from the provided list.

  Finalists:
  {json_array_of_story_id_title_domain_topic_tag_composite_score_points_is_ask_hn_rationale}
  ```
- **Output Schema (Pydantic):**
  ```python
  class SelectedFinalist(BaseModel):
      story_id: int
      final_rank: int = Field(ge=1)
      dedupe_group: str = Field(max_length=60)


  class DedupeSelectionResponse(BaseModel):
      selected: list[SelectedFinalist]
  ```
- **Post-validation:** Filter out any unknown `story_id`, deduplicate `story_id`s preserving first occurrence, truncate to `target_limit`. If the LLM returned fewer than `min(target_limit, len(pool))`, deterministically backfill from remaining pool entries by `composite_score DESC, points DESC`.

---

## 6. Stage 2: Article & Comment Fetching (`fetcher.py`)

### 6.1 Article Fetching & Fallback Classification
Process selected stories concurrently with `asyncio.Semaphore(8)` (separate from Firebase semaphore) using a shared `httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(20.0), headers={"User-Agent": "Mozilla/5.0 (compatible; HNAnthologyBot/0.1; +https://news.ycombinator.com)"})`.

**Decision Flow (in exact order):**
1. **Ask HN / Self-post (`not story.url`):**
   - `extraction_status = "ask_hn"`
   - Populate `article_text` from the Firebase root story's `text` field converted via `hn_html_to_text()` (or Algolia `story_text` if Firebase `text` is empty).
2. **Pre-flight URL Pattern Check (no HTTP GET needed):**
   - Path ends with `.pdf` (case-insensitive) or `arxiv.org/pdf/` -> `extraction_status = "fallback_pdf"`, `extraction_note = "PDF document"`.
   - Host in `{"youtube.com", "youtu.be", "m.youtube.com", "vimeo.com", "twitch.tv"}` -> `extraction_status = "fallback_video"`, `extraction_note = "Video link"`.
   - Host in `{"x.com", "twitter.com", "reddit.com", "old.reddit.com", "news.ycombinator.com"}` -> `extraction_status = "fallback_non_article"`, `extraction_note = "Social/discussion link"`.
   - Host in `{"github.com", "gitlab.com"}` AND path does NOT end with `.md`/`.rst`/`.txt` -> `extraction_status = "fallback_non_article"`, `extraction_note = "Code repository page"`.
3. **HTTP Fetch & Content Validation:**
   - Stream response via `client.stream("GET", url)` and abort if `Content-Length > 5_000_000` or read bytes exceed `5 MB` (`fallback_non_article`, `"Response exceeded 5 MB limit"`).
   - If status in `{401, 402, 403, 451}` -> `extraction_status = "fallback_paywall"`, `extraction_note = f"HTTP {status_code}"`.
   - If status != 200 -> `extraction_status = "fallback_http_error"`, `extraction_note = f"HTTP {status_code}"`.
   - Check `Content-Type` header (lowercased, stripped of charset):
     - `"application/pdf"` -> `fallback_pdf`.
     - Not starting with `"text/html"` or `"application/xhtml+xml"` -> `fallback_non_article`, `extraction_note = f"Non-HTML content-type: {content_type}"`.
4. **`trafilatura` Extraction & Paywall Heuristics:**
   - Run `trafilatura.extract(html, url=str(response.url), include_comments=False, include_tables=True, favor_precision=True, output_format="txt")` inside `asyncio.to_thread(...)` so CPU-bound parsing does not block the event loop.
   - If result is `None` or empty -> `fallback_extraction_failed`, `"Trafilatura returned empty content"`.
   - Compute `word_count = len(text.split())`.
   - Check paywall/gate markers (case-insensitive substring match against `PAYWALL_MARKERS`: `"subscribe to continue"`, `"sign in to read"`, `"this article is for subscribers"`, `"create a free account to read"`, `"already a subscriber"`, `"verify you are human"`, `"enable javascript and cookies"`, `"please turn off your ad blocker"`):
     - If `word_count < 400` and any marker matches (or domain in `KNOWN_PAYWALL_DOMAINS` and `word_count < 350`) -> `fallback_paywall`, `"Paywall or anti-bot gate detected"`.
   - If `word_count < 200` -> `fallback_extraction_failed`, `f"Extracted text too short ({word_count} words < 200)"`.
   - Otherwise -> `extraction_status = "ok"`, store full extracted `article_text` and `article_word_count`.

**EPUB Display Labels for Non-`ok` Statuses:**
- `ask_hn`: `"Ask HN Discussion"` (not a fallback; normal Ask HN entry)
- `fallback_paywall`: `"HN-Thread-Only Synthesis (Paywalled Article)"`
- `fallback_pdf`: `"HN-Thread-Only Synthesis (PDF Document)"`
- `fallback_video`: `"HN-Thread-Only Synthesis (Video Link)"`
- `fallback_non_article`: `"HN-Thread-Only Synthesis (Non-Article Link)"`
- `fallback_http_error`: `"HN-Thread-Only Synthesis (Article Unavailable)"`
- `fallback_extraction_failed`: `"HN-Thread-Only Synthesis (Extraction Unavailable)"`

### 6.2 Official HN Firebase Comment Tree Fetching
- **Endpoint:** `https://hacker-news.firebaseio.com/v0/item/{item_id}.json`
- **Concurrency:** `asyncio.Semaphore(12)` on a shared `httpx.AsyncClient(timeout=15.0)`.
- **Order Guarantee:** ALWAYS traverse `item["kids"]` in exact array index order (upvote-ranked by HN). NEVER use Algolia for comment ordering or comment fetching.
- **Level-by-Level Fetch & Prune Budget (per story):**
  1. Fetch root story item `{story_id}`. Read `kids[:35]`.
  2. **Level 1 (root comments):** Fetch all IDs in `kids[:35]` concurrently. Filter & clean in original `kids` index order; keep first `18` valid root comments.
  3. **Level 2 (direct replies):** For each kept Level-1 comment, gather `kids[:6]`. Fetch all Level-2 IDs concurrently in one batch. For each Level-1 comment, filter & clean its children in original `kids` order; keep first `3` valid replies.
  4. **Level 3 (replies-to-replies):** For each kept Level-2 comment, gather `kids[:4]`. Fetch all Level-3 IDs concurrently in one batch. For each Level-2 comment, filter & clean its children in original `kids` order; keep first `2` valid replies.
  5. **Max Depth:** Strictly `<= 3` (Level 1 -> Level 2 -> Level 3).
- **Pruning Rules (applied at every level):**
  - Drop if item is `None`, `item.get("deleted") is True`, `item.get("dead") is True`, or `item.get("type") != "comment"`.
  - Drop if `item.get("text")` is empty/None or `item.get("by")` is missing.
  - Convert raw HTML via `hn_html_to_text(raw_html)`.
  - Drop if cleaned text equals or contains `[dead]` or `[flagged]`.
  - Drop if `len(cleaned_text.strip()) < 50`.
- **HN HTML-to-Text Converter (`hn_html_to_text`):**
  - Implemented with Python stdlib `html.parser.HTMLParser` + `html.unescape`.
  - Handles HN's exact markup:
    - `<p>` -> double newline `\n\n`
    - `<pre><code>...</code></pre>` -> fenced block `\n```\n...\n```\n` (preserving indentation)
    - inline `<code>...</code>` -> backticks `` `...` ``
    - `<i>...</i>` -> `*...*`
    - `<a href="URL">label</a>` -> if `label` is a truncated version of `URL` (common on HN, e.g. `https://example.com/very/lo...`), emit `URL`; otherwise emit `label (URL)`.
    - Unescape all HTML entities (`&#x27;`, `&quot;`, `&gt;`, `&amp;`, etc.).
    - Collapse 3+ consecutive newlines to `\n\n` and strip leading/trailing whitespace.

---

## 7. Stage 3 & Stage 4: LLM Synthesis, Clustering & Cost Guardrail (`llm.py`)

### 7.1 Model Selection & Pricing Table (`models.py`)
```python
MODEL_STAGE1_SCORE = "gemini-2.5-flash-lite"
MODEL_STAGE1_DEDUPE = "gemini-2.5-flash"
MODEL_STAGE3_SYNTHESIS = "gemini-2.5-pro"
MODEL_STAGE4_CLUSTER = "gemini-2.5-flash"

# USD per 1,000,000 tokens (Gemini API Standard Tier, verified 2026)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    # model_name: (input_usd_per_1m, output_usd_per_1m)
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
}
```
Actual cost calculation from `response.usage_metadata`:
- `input_tokens = usage.prompt_token_count or 0`
- `output_tokens = (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)` (Gemini 2.5 thinking tokens are billed at the output token rate).
- `cost_usd = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000`.

### 7.2 Pre-Flight Cost Estimation Math
Before running uncached Stage 3 synthesis:
- For each uncached story:
  - Build the exact prompt string (with article truncated to 60,000 chars and serialized comment tree truncated to 50,000 chars).
  - `est_input_tokens = max(1, len(prompt_text) // 4)`
  - `est_output_tokens = 2_400` (conservative estimate: ~1,200 JSON output tokens + ~1,200 thinking tokens for `gemini-2.5-pro`).
- Add Stage 4 clustering estimate if uncached (`~4,000` input, `~1,500` output on `gemini-2.5-flash`).
- Display formatted table:
  ```text
  === Stage 3 Synthesis Cost Estimate ===
  Model:                gemini-2.5-pro
  Stories to process:   50 (0 cached, 50 uncached)
  Est. input tokens:    ~580,000
  Est. output tokens:   ~120,000 (incl. thinking)
  Est. total cost:      ~$1.93 USD
  =======================================
  ```

### 7.3 Retry & Backoff Policy
- Wrap every `client.models.generate_content(...)` call in a retry helper:
  - Max attempts: `4` (1 initial + 3 retries).
  - Retryable errors: `google.genai.errors.APIError` with status code in `{429, 500, 502, 503, 504}`, `TimeoutError`, `ConnectionError`.
  - Backoff: `min(16.0, (2.0 ** attempt) + random.uniform(0.1, 0.6))` seconds.
- Same retry policy for `httpx` Algolia and Firebase calls (3 retries on 429/5xx/timeouts).

### 7.4 Stage 3: High-Signal Entry Synthesis Prompt & Schema
- **Model:** `gemini-2.5-pro`
- **Prompt Version:** `"v1"`
- **Prompt Template:**
  ```text
  You are an editorial writer for "Timeless Hacker News", a curated e-book anthology.
  Your job is to distill a Hacker News post and its top-ranked community discussion into a
  high-signal, intellectually honest, enduring book entry.

  STORY METADATA:
  - Title: {title}
  - Domain: {domain}
  - Date: {created_at_date}
  - Points: {points} | Comments: {num_comments}
  - Extraction Status: {extraction_status} ({extraction_label})

  SOURCE CONTENT:
  {article_or_ask_hn_text_or_fallback_notice}

  TOP-RANKED HACKER NEWS DISCUSSION (in official upvote-ranked order):
  {formatted_comment_tree}

  INSTRUCTIONS:
  1. read_original_verdict: Choose "Summary Sufficient" or "Must-Read Original", with a crisp
     1-sentence read_original_reason. Use "Must-Read Original" only when the original prose,
     diagrams, code listings, or depth genuinely cannot be replaced by a summary.
  2. summary_paragraphs: Write 2-4 clear, engaging paragraphs summarizing the core thesis,
     evidence, and context of the article (or Ask HN prompt).
     - CRITICAL: If Extraction Status is an HN-thread-only fallback, NEVER invent or hallucinate
       article details not evidenced in the HN discussion. Explicitly synthesize what the
       discussion reveals about the piece and its central ideas.
  3. core_takeaways: 3-5 sharp, non-generic takeaways capturing the HN collective wisdom
     (practical engineering lessons, historical context, nuances, or mental models).
  4. counterargument_steelman: A tight 2-4 sentence paragraph presenting the strongest
     counterargument, critique, or steelman raised by HN commenters.
  5. standout_quotes: Select 2-4 verbatim (or lightly trimmed with [...]) standout quotes from
     the provided HN comments that showcase real war stories, domain expertise, or sharp wit.
     - CRITICAL: Every `username` MUST exactly match an author username present in the provided
       comments above. Do NOT fabricate quotes or usernames.
  6. theme_keywords: 2-4 concise thematic tags (e.g. "distributed systems", "career craft").

  Return strict JSON matching the schema.
  ```
- **Output Schema (Pydantic):**
  ```python
  class StandoutQuote(BaseModel):
      username: str = Field(min_length=1, max_length=64)
      quote: str = Field(min_length=20, max_length=1200)
      context: str = Field(max_length=200)


  class SynthesizedEntry(BaseModel):
      read_original_verdict: Literal["Summary Sufficient", "Must-Read Original"]
      read_original_reason: str = Field(min_length=10, max_length=300)
      summary_paragraphs: list[str] = Field(min_length=2, max_length=4)
      core_takeaways: list[str] = Field(min_length=3, max_length=5)
      counterargument_steelman: str = Field(min_length=30, max_length=1200)
      standout_quotes: list[StandoutQuote] = Field(min_length=2, max_length=4)
      theme_keywords: list[str] = Field(min_length=2, max_length=4)
  ```
- **Post-Generation Integrity Check:**
  - Extract the set of valid `by` usernames from the fetched comment tree.
  - Verify every `StandoutQuote.username` is in `valid_usernames` (case-insensitive lookup normalized back to canonical HN casing). If a quote has a hallucinated username, drop that quote and log a warning (only failing if 0 valid quotes remain, in which case retry once).

### 7.5 Stage 4: Thematic Chapter Clustering Prompt & Schema
- **Model:** `gemini-2.5-flash` (single call).
- **Target Chapter Scaling:**
  - `N < 4`: `1` chapter
  - `4 <= N <= 6`: `2` chapters (pilot `--limit 5` -> 2 clean chapters)
  - `7 <= N <= 15`: `3` chapters
  - `16 <= N <= 30`: `4` chapters
  - `N > 30`: `5` or `6` chapters (prompt requests `5-6` chapters for ~50 entries)
- **Output Schema (Pydantic):**
  ```python
  class ChapterSpec(BaseModel):
      chapter_number: int = Field(ge=1)
      title: str = Field(min_length=3, max_length=100)
      subtitle: str = Field(min_length=10, max_length=260)
      story_ids: list[int] = Field(min_length=1)


  class ClusteringResponse(BaseModel):
      chapters: list[ChapterSpec] = Field(min_length=1, max_length=8)
  ```
- **Deterministic Integrity Repair:**
  - Remove any `story_id` not in the input set.
  - Remove duplicate `story_id`s across chapters (keep first occurrence).
  - Append any omitted input `story_id`s to the smallest chapter.
  - Drop empty chapters and renumber `1..K` sequentially.

---

## 8. Stage 5: EPUB Structure, CSS & Strict Validation (`epub.py`)

### 8.1 Book Structure (`ebooklib`)
- **Metadata:**
  - `identifier`: `f"urn:hn-anthology:{start_date}:{end_date}"`
  - `title`: `"Timeless Hacker News"`
  - `language`: `"en"`
  - `author`: `"Hacker News Community (Compiled by HN Anthology)"`
- **Spine & Files:**
  1. `title.xhtml` — Clean typographic title page (Title, date range subtitle, entry count, generation date, brief editorial note explaining "Read Original?" badges and HN-Thread-Only labels).
  2. `nav` (EPUB 3 Navigation Document `nav.xhtml`) + `ncx` (`toc.ncx` for Kindle/EPUB 2).
  3. For each Chapter `c` (`1..K`):
     - `chapter_{c:02d}.xhtml` — Chapter opener page (`Chapter {c}`, title, italic subtitle, list of entries in this chapter).
     - For each Entry `e` in Chapter `c`:
       - `entry_{story_id}.xhtml` — Starts on a fresh page on e-readers.
         - **Metadata Header:** Title (`<h1>`), domain, date (`YYYY-MM-DD`), `{points} points · {num_comments} comments`, clickable original URL (when present) and HN discussion link (`https://news.ycombinator.com/item?id={story_id}`).
         - **Status & Verdict Badges:**
           - If HN-thread-only fallback: prominent bordered badge (e.g. `HN-Thread-Only Synthesis (Paywalled Article)`).
           - `"Read Original?"` badge: `Must-Read Original` or `Summary Sufficient` followed by the 1-sentence reason.
         - **Summary Section:** `<h2>Summary</h2>` (or `<h2>The Prompt & Context</h2>` for Ask HN) + 2–4 `<p>` paragraphs.
         - **HN Collective Wisdom Section:** `<h2>Hacker News Collective Wisdom</h2>`
           - `<h3>Core Takeaways</h3>` -> `<ul><li>...</li></ul>`
           - `<h3>Strongest Counterargument</h3>` -> `<p>...</p>`
           - `<h3>Standout Voices</h3>` -> 2–4 `<blockquote>` blocks with quote text, brief context, and `<cite>— username</cite>`.
- **Nested TOC:**
  ```python
  book.toc = [
      epub.Link("title.xhtml", "Title Page", "title"),
      *[
          (
              epub.Section(
                  f"Chapter {ch.chapter_number}: {ch.title}", f"chapter_{ch.chapter_number:02d}.xhtml"
              ),
              [
                  epub.Link(f"entry_{e.story_id}.xhtml", e.title, f"entry_{e.story_id}")
                  for e in ch.entries
              ],
          )
          for ch in chapters
      ],
  ]
  ```

### 8.2 E-Ink & Dark-Mode-Safe CSS (`styles/anthology.css`)
**Hard rule:** ZERO `color:` properties and ZERO `background` / `background-color` properties anywhere in the CSS. Borders use `currentColor` so they adapt automatically to Light, Sepia, and Dark themes on Kindle, Kobo, and Apple Books.

```css
body {
  font-family: Georgia, "Bookerly", serif;
  line-height: 1.55;
  margin: 1em 1.1em;
}

h1, h2, h3 {
  font-family: -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
  line-height: 1.25;
  page-break-after: avoid;
  break-after: avoid;
}

h1 { font-size: 1.5em; margin: 0 0 0.4em 0; }
h2 { font-size: 1.15em; margin: 1.4em 0 0.5em 0; border-bottom: 1px solid currentColor; padding-bottom: 0.2em; }
h3 { font-size: 1.0em; margin: 1.1em 0 0.35em 0; }

p { margin: 0 0 0.85em 0; }
ul { margin: 0.4em 0 0.9em 1.2em; padding: 0; }
li { margin-bottom: 0.45em; }

.title-page { text-align: center; margin-top: 25%; }
.title-page h1 { font-size: 2.1em; margin-bottom: 0.3em; }
.title-subtitle { font-size: 1.15em; font-style: italic; margin-bottom: 1.5em; }
.title-meta { font-size: 0.9em; margin-top: 2em; }

.chapter-opener { margin-top: 18%; }
.chapter-label { font-size: 0.9em; text-transform: uppercase; letter-spacing: 0.1em; }
.chapter-subtitle { font-style: italic; margin-top: 0.6em; }

.meta-box {
  border-top: 1px solid currentColor;
  border-bottom: 1px solid currentColor;
  padding: 0.6em 0;
  margin: 0.6em 0 1em 0;
  font-size: 0.88em;
  line-height: 1.45;
  page-break-inside: avoid;
  break-inside: avoid;
}

.meta-links { margin-top: 0.3em; word-break: break-all; }

.badge-row { margin: 0.6em 0 1em 0; }
.badge {
  display: inline-block;
  border: 1px solid currentColor;
  padding: 0.15em 0.5em;
  font-size: 0.82em;
  font-weight: bold;
  margin-right: 0.4em;
}
.verdict-reason { font-size: 0.92em; font-style: italic; margin-top: 0.35em; }

blockquote.hn-quote {
  border-left: 3px solid currentColor;
  margin: 0.9em 0;
  padding: 0.2em 0 0.2em 0.9em;
  page-break-inside: avoid;
  break-inside: avoid;
}
blockquote.hn-quote p { margin-bottom: 0.4em; }
.quote-context { font-size: 0.85em; font-style: italic; margin-bottom: 0.3em; }
.quote-author { display: block; font-size: 0.88em; font-style: normal; font-weight: bold; text-align: right; }
```

### 8.3 XML Sanitization & Strict Send-to-Kindle Validator
- **Sanitization before XHTML rendering:**
  - Strip XML 1.0 illegal control characters (`[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]`).
  - Escape all interpolated text and attribute values with `html.escape(text, quote=True)`.
  - Ensure every generated XHTML document has the proper XML declaration + XHTML namespace (`xmlns="http://www.w3.org/1999/xhtml"`).
- **Post-Build Validator (`validate_epub(path: Path) -> ValidationReport`):**
  1. Open `.epub` with `zipfile.ZipFile`.
  2. Assert `namelist()[0] == "mimetype"`, `getinfo("mimetype").compress_type == zipfile.ZIP_STORED`, and exact content `b"application/epub+zip"`.
  3. Assert `META-INF/container.xml` exists and parses cleanly.
  4. Parse EVERY file ending in `.xhtml`, `.html`, `.opf`, `.ncx`, or `.xml` using `lxml.etree.XMLParser(recover=False)`. Collect and raise `EpubValidationError` on any syntax error with filename + line/column.
  5. Verify `nav.xhtml`, `toc.ncx`, and `content.opf` exist and all internal `href`/`src` targets resolve to existing archive members.
  6. Scan all `.css` files in the archive with a regex asserting ZERO `(?<![a-z-])color\s*:` or `(?<![a-z-])background(?:-color)?\s*:` declarations.

---

## 9. Offline Fixture Test Strategy (`tests/`)

All tests run 100% offline with zero live network or Gemini API calls (`uv run pytest`).

| Test File | Scope & Key Assertions |
|---|---|
| `test_algolia.py` | Calendar-month slicing across year boundaries & leap years; pilot-mode 2-month window & candidate cap; URL normalization (`www.`, `utm_*`, trailing slash, fragments); deduplication keeping higher-points story; Ask HN self-post dedupe by `story_id`. |
| `test_fetcher.py` | `hn_html_to_text()` handling `<p>`, `<i>`, `<code>`, `<pre><code>`, `<a href>`, HTML entities; Firebase comment tree preserving exact `kids[]` order; depth `<= 3` cap; dropping `[dead]`, `[flagged]`, `deleted`, and `<50`-char replies; URL pre-classification (PDF, YouTube, GitHub); `trafilatura` extraction on `article_good.html` vs paywall fallback on `article_paywall.html` vs HTTP 403/404 fallbacks. |
| `test_db.py` | Schema creation, WAL mode, idempotent upserts across all 6 tables, resume queries returning only uncached `story_id`s, `cluster_key` caching. |
| `test_llm.py` | Mocked `google-genai` client; batch scoring parsing & composite score calculation; Stage 1C dedupe + deterministic backfill; Stage 3 synthesis + hallucinated-username stripping; Stage 4 clustering + missing/duplicate ID repair; retry/backoff on 429; pre-flight cost estimation math. |
| `test_epub.py` | Compiles EPUB from fixture data (including both `ok` and `fallback_paywall` + `ask_hn` entries, plus tricky `&`, `<script>`, quotes, Unicode, and control chars); runs `validate_epub()` and asserts pass; verifies dark-mode CSS rule (no `color:`/`background`); verifies `validate_epub()` rejects a deliberately malformed `.epub` with unescaped `&`. |
| `test_pipeline_e2e.py` | Runs the full CLI pipeline end-to-end with `httpx.MockTransport` (serving Algolia, Firebase, and article fixtures) and a mocked LLM client into a `tmp_path` SQLite DB + `.epub`: asserts all DB tables populated, `.epub` passes strict validation, and a second run with `--rebuild-epub` succeeds with **0** HTTP calls and **0** LLM calls. |

---

## 10. Verification Checklist for Build Phase
Before completing the Build Phase, the implementer must:
1. Run `uv sync` and verify `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src tests`, and `uv run pytest` all pass with zero warnings/errors and zero suppressions.
2. Execute a live **pilot run** (`uv run hn-anthology --limit 5 --output data/pilot.epub`) using the configured `.env` `GEMINI_API_KEY`, confirming:
   - End-to-end Algolia discovery, Gemini scoring/dedupe, `trafilatura` + Firebase fetching, Gemini Pro synthesis, clustering, and `.epub` compilation + strict XHTML validation all succeed.
   - Re-running with `--rebuild-epub` completes instantaneously with 0 API calls.
3. Never commit `.env`, `data/*.db`, or `data/*.epub` to git, and keep all work on branch `feat/hn-anthology-epub`.
