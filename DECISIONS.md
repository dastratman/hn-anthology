# Architectural & Engineering Decisions

**Date:** 2026-12-13  
**Project:** Timeless Hacker News EPUB Anthology (`hn-anthology`)  
**Branch:** `feat/hn-anthology-epub`

This document records every significant architecture, model, library, schema, concurrency, CSS, and scoping decision made during Phase 1 (Design) along with rationale and alternatives considered.

---

## D-01: Google Gemini SDK — `google-genai` over `google-generativeai`
- **Decision:** Use the official `google-genai` SDK (`from google import genai; from google.genai import types`).
- **Rationale:** `google-generativeai` is deprecated. `google-genai` natively supports Gemini 2.5 models, structured JSON output directly from Pydantic models via `response_mime_type="application/json"` and `response_schema=...`, and exposes `response.usage_metadata` (including `thoughts_token_count`) for accurate cost tracking.
- **Alternatives Considered:** Raw `httpx` REST calls to `generativelanguage.googleapis.com` (more boilerplate for schema conversion and error handling), `litellm` (unnecessary abstraction layer and heavy dependency tree when Gemini is the single provider).

## D-02: Tiered Gemini Model Selection & Pricing Assumptions
- **Decision:**
  - **Stage 1B (Batch Timelessness Scoring, ~1,200 candidates):** `gemini-2.5-flash-lite` (GA) — ~$0.10 / 1M input, ~$0.40 / 1M output.
  - **Stage 1C (Topic Dedupe of ~80 Finalists) & Stage 4 (Chapter Clustering of ~50 Entries):** `gemini-2.5-flash` (GA) — ~$0.30 / 1M input, ~$2.50 / 1M output.
  - **Stage 3 (Deep Entry Synthesis of ~50 Entries):** `gemini-2.5-pro` (GA) — ~$1.25 / 1M input (<=200k context), ~$10.00 / 1M output (including thinking tokens).
- **Rationale:**
  - All three models are verified available on the configured API key and are GA (avoiding preview instability or sudden deprecation on `*-preview` endpoints).
  - Batching 20 candidates per call on `gemini-2.5-flash-lite` scores a full year of ~1,200 candidates in ~60 calls for < $0.03.
  - Using `gemini-2.5-flash` for the two single-call editorial curation tasks (80-item topic dedupe and 50-item chapter clustering) provides noticeably stronger thematic judgment than `flash-lite` for < $0.02 total.
  - Using `gemini-2.5-pro` for Stage 3 maximizes writing quality, steelmanning nuance, and faithfulness to source quotes while keeping a full 50-entry anthology around ~$1.85–$2.50 (and a 5-entry pilot around ~$0.20).
- **Alternatives Considered:** `gemini-3.1-pro-preview` (preview status carries higher latency/quota volatility; can be swapped via a single constant in `models.py` if desired later), `gemini-2.5-flash` for Stage 3 (cheaper, but noticeably less editorial depth and weaker steelmanning on complex technical debates).

## D-03: Two-API HN Strategy — Algolia for Discovery, Official Firebase for Comments
- **Decision:** Use HN Algolia API (`/api/v1/search`) sliced by calendar month for story discovery (`story` + `ask_hn`), and HN Official Firebase API (`/v0/item/{id}.json`) exclusively for comment trees.
- **Rationale:**
  - Algolia has a 1,000-hit cap per query; slicing by calendar month guarantees full-year coverage (~1,000–1,500 candidates) without losing top stories from earlier months.
  - Algolia's `/items/{id}` endpoint does **not** preserve HN's upvote-ranked comment ordering. The official Firebase API's `kids[]` array is the only authoritative source of HN's community ranking.
- **Alternatives Considered:** Scraping `news.ycombinator.com/item?id=...` HTML directly (fragile, violates rate-limit etiquette, risks IP bans), Algolia `/items/{id}` for comments (wrong ordering — explicitly forbidden).

## D-04: Pilot Mode Discovery Scoping (`--limit <= 10`)
- **Decision:** When `--limit <= 10` (e.g. `--limit 5`), automatically scope Stage 1 discovery to the most recent 2 calendar months inside `[start, end]` and cap candidates to `min(max(limit * 8, 30), 50)` (40 candidates for `--limit 5`: ~32 top stories + ~8 Ask HN).
- **Rationale:** A pilot run should validate the entire pipeline end-to-end in under a minute and for ~$0.20, rather than pulling and scoring 1,400 candidates across 12 months just to output 5 entries.
- **Alternatives Considered:** Adding a separate `--pilot` boolean flag (redundant with `--limit 5` and creates confusing combinations like `--pilot --limit 50`).

## D-05: Separate HTTP Fetch (`httpx`) + Local `trafilatura.extract()`
- **Decision:** Fetch linked article HTML with `httpx.AsyncClient` (enforcing 20s timeout, 5 MB body cap, HTTP 200 status, and `text/html` content-type) and pass the HTML string to `trafilatura.extract()` via `asyncio.to_thread()`.
- **Rationale:**
  - Calling `trafilatura.fetch_url()` directly hides HTTP status codes (making 403 paywall vs 404 vs non-HTML classification harder) and blocks the async event loop.
  - Decoupling `httpx` from `trafilatura.extract()` also makes offline unit testing trivial using `httpx.MockTransport` and local HTML fixtures.
- **Alternatives Considered:** `trafilatura.fetch_url()` directly (opaque status/headers, sync-only), `readability-lxml` (lower precision on modern blogs/docs than `trafilatura`), Playwright/headless browser (massive dependency footprint, slow, unnecessary when HN-thread-only fallback handles JS-walled/paywalled sites cleanly).

## D-06: Polite Concurrency Limits & Level-by-Level Comment Fetching
- **Decision:** Use `asyncio.Semaphore(12)` for Firebase comment fetches and `asyncio.Semaphore(8)` for external article fetches; fetch Firebase comments level-by-level with strict per-level budgets (top 35 L1 -> keep 18; top 6 L2 per L1 -> keep 3; top 4 L3 per L2 -> keep 2; max depth `<= 3`).
- **Rationale:**
  - A viral HN thread can have 800+ comments. Fetching all 800 items wastes bandwidth and time when we only feed the top ~18 root threads into the LLM.
  - Fetching 35 L1 candidates provides enough buffer to survive `[dead]`, `[flagged]`, deleted, and `<50`-char pruning while still yielding 15–20 high-signal root comments in exact `kids[]` order.
  - Semaphore(12) keeps total comment-fetch time for 50 stories under ~25 seconds without hammering Firebase.
- **Alternatives Considered:** Recursive unbounded tree fetch (slow, wastes thousands of requests), synchronous `requests` loop (10x slower).

## D-07: Stdlib `html.parser` for HN Comment HTML Conversion
- **Decision:** Implement `hn_html_to_text()` using Python's stdlib `html.parser.HTMLParser` + `html.unescape` rather than adding BeautifulSoup.
- **Rationale:** HN comment HTML uses a tiny, fixed tag subset (`<p>`, `<i>`, `<code>`, `<pre>`, `<a href>`). A ~50-line `HTMLParser` subclass converts it deterministically, preserves `<pre><code>` blocks and un-truncates HN's abbreviated `<a href>` link labels, requires zero extra dependencies, and is easy to exhaustively unit-test.
- **Alternatives Considered:** `beautifulsoup4` (extra dependency for 5 HTML tags), regex stripping (fragile on nested tags and entities).

## D-08: SQLite Caching Schema & Granular Resume Semantics
- **Decision:** Store every pipeline stage in local SQLite (`WAL` mode, `foreign_keys=ON`) across 6 tables (`runs`, `candidates`, `filtered`, `fetched`, `summarized`, `chapters` + `chapter_entries`), committing each story individually in Stages 2 and 3.
- **Rationale:**
  - Per-story commits mean a Ctrl+C, transient network outage, or quota exhaustion at story 37/50 loses zero completed work; re-running the exact same CLI command resumes at story 38.
  - Keying `chapters` by `cluster_key = sha256(sorted(story_ids) + target_chapters)` lets `--rebuild-epub` regenerate the `.epub` with zero API calls (and even without `GEMINI_API_KEY` set) while still auto-invalidating if the story set changes.
- **Alternatives Considered:** JSON flat files in a cache directory (harder to query uncached deltas, prone to partial-write corruption, no relational integrity).

## D-09: Cost Guardrail Confirmation Behavior
- **Decision:** Always print the pre-flight token & USD cost estimate before Stage 3 synthesis. Auto-proceed when `--yes` is passed OR when it is a pilot run (`--limit <= 5` and `uncached_count <= 5`). Require interactive `[y/N]` confirmation for any run with `> 5` uncached synthesis calls (failing cleanly with exit code 2 if stdin is non-interactive without `--yes`).
- **Rationale:** Protects the user from accidental multi-dollar full runs while keeping 5-entry pilot runs and scripted `--yes` runs frictionless.
- **Alternatives Considered:** Requiring `--yes` even on 5-entry pilot runs (annoying friction for quick smoke tests), skipping confirmation entirely (violates cost guardrail requirement).

## D-10: EPUB Structure — One XHTML per Entry + Nested TOC
- **Decision:** Emit `title.xhtml`, one `chapter_{nn}.xhtml` opener per chapter, and one `entry_{story_id}.xhtml` per story, linked via a nested EPUB 3 (`nav.xhtml`) + EPUB 2 (`toc.ncx`) table of contents.
- **Rationale:**
  - Each story starts cleanly at the top of a new page on Kindle/Kobo without relying on inconsistent CSS `page-break-before` support.
  - Readers can jump directly to either a thematic chapter or an individual story from the e-reader TOC.
  - Smaller per-entry XHTML documents render faster on e-ink devices.
- **Alternatives Considered:** One giant XHTML file per chapter containing 8–10 stories (clunky TOC navigation, inconsistent page breaks between entries).

## D-11: E-Ink & Dark-Mode-Safe CSS + Strict Send-to-Kindle Validation
- **Decision:** Forbid all `color:` and `background` / `background-color` CSS properties (using `currentColor` for borders and badges) and run a post-build strict validator (`lxml.etree.XMLParser(recover=False)`) over every `.xhtml`, `.opf`, `.ncx`, and `.xml` file inside the generated `.epub` ZIP.
- **Rationale:**
  - Amazon Send-to-Kindle silently rejects or corrupts EPUBs with malformed XML/XHTML (e.g. unescaped `&`, invalid control characters, broken `toc.ncx` links).
  - Hardcoded text or background colors break Kindle Dark Mode and Sepia themes, causing invisible text or jarring white boxes.
  - Enforcing both rules programmatically inside `validate_epub()` and unit tests guarantees regressions are caught immediately.
- **Alternatives Considered:** Relying on external `epubcheck` Java binary (requires JVM installation on Windows; pure-Python `lxml` strict XML + ZIP + link + CSS validation is zero-setup and catches the exact failure modes Send-to-Kindle enforces).

## D-12: CLI & Tooling — Stdlib `argparse`, `uv`, `ruff`, `mypy`, `pytest`
- **Decision:** Use stdlib `argparse` for the CLI, `uv` for environment/dependency management, `ruff` for linting & formatting, `mypy --strict` for static typing, and `pytest` + `httpx.MockTransport` for 100% offline fixture testing.
- **Rationale:** Keeps the dependency graph lean, aligns with the verified Python 3.14.4 + `uv` environment on Windows 11, and integrates cleanly into `mise.toml`'s `[tasks.check]`.
- **Alternatives Considered:** `typer` / `click` (unnecessary extra dependency for 8 straightforward flags).

## D-13: Live Model Migration — `gemini-3.5-flash-lite`, `gemini-3.5-flash`, `gemini-3.8-flash`
- **Decision:** Update the active runtime model constants in `models.py` from `gemini-2.5-flash-lite` / `gemini-2.5-flash` / `gemini-2.5-pro` to `gemini-3.5-flash-lite` (Stage 1B), `gemini-3.5-flash` (Stage 1C & Stage 4), and `gemini-3.8-flash` (Stage 3).
- **Rationale:** Although `gemini-2.5-*` still appear in `models.list()`, live `generateContent` calls on the configured API key return HTTP `404 NOT_FOUND` stating they are no longer available to new users and explicitly recommending `gemini-3.5-flash-lite` and `gemini-3.8-flash`. All three target models were verified live with structured JSON (`response_mime_type="application/json"` + Pydantic `response_schema`).
- **Alternatives Considered:** Keeping `gemini-2.5-*` (broken at runtime with 404).
