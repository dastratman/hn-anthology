# Timeless Hacker News EPUB Anthology (`hn-anthology`)

A lean, resumable Python CLI pipeline that turns the last 12 months of Hacker News into a Kindle-ready EPUB anthology of ~50 enduring stories and community discussions.

## What It Does
1. **Discovery (Algolia):** Slices the date window by calendar month to avoid Algolia's 1,000-hit cap, pulling top stories (`num_comments >= 40`) plus top `Ask HN` threads, deduplicated by normalized URL.
2. **Timelessness Filter & Topic Dedupe (Gemini):** Scores candidates on 5-year timelessness and insight density (`gemini-3.5-flash-lite`), excludes breaking news/drama/releases/funding/obituaries, and deduplicates overlapping topics (`gemini-3.5-flash`) while preserving `Ask HN` representation.
3. **Article, PDF & Comment Fetching:** Extracts HTML articles with `trafilatura` and PDFs with `pypdf` (transparently falling back to HN-thread-only synthesis for paywalls/videos/repos/unreadable PDFs). Fetches comment trees concurrently from HN's official Firebase API (`kids[]` order preserved) and prunes to top ~18 root threads (depth <= 3).
4. **High-Signal Synthesis & Humanized Prose:** Generates structured entries (`gemini-3.8-flash`) with a `Read Original?` badge, concise summary, core takeaways, strongest counterargument, and 2–4 verbatim HN quotes with verified usernames. Anti-slop prose rules are baked in, and `--humanize` runs an optional editorial polish pass (`gemini-3.5-flash`) that mechanically leaves quotes untouched.
5. **SQLite Cache & Send-to-Kindle EPUB:** Caches every stage in `data/hn_anthology.db`, prints a pre-flight USD cost estimate before paid batches, generates a minimal typographic cover and reading-time estimates, uses dark-mode/e-ink-safe CSS (zero hardcoded colors), and runs strict XML/XHTML + link validation.

## Quickstart
1. Install dependencies with [`uv`](https://docs.astral.sh/uv/):
   ```powershell
   uv sync
   ```
2. Add your Google Gemini API key to `.env` (gitignored):
   ```env
   GEMINI_API_KEY=your_key_here
   ```
3. Run a fast 5-entry pilot (~$0.16):
   ```powershell
   uv run hn-anthology --limit 5 --output data/pilot.epub
   ```
4. Run a full 50-entry 12-month anthology (~$1.75):
   ```powershell
   uv run hn-anthology --limit 50 --output data/hn_anthology_last_12m.epub
   ```

## Useful Flags
- `--start YYYY-MM-DD --end YYYY-MM-DD` — Custom date window (defaults to last 12 months).
- `--limit N` — Target entry count (`<= 10` activates fast 2-month pilot discovery).
- `--yes` / `-y` — Skip interactive cost confirmation prompt.
- `--rebuild-epub` — Recompile the EPUB from cached SQLite entries at `$0` API cost.
- `--recluster` — Re-run Stage 4 thematic chapter clustering.
- `--humanize` — Run the `blader/humanizer` prose polish pass on un-humanized cached entries.
- `--verbose` / `-v` — Enable DEBUG logging (including third-party HTTP/SDK logs).

## Development Checks
```powershell
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
uv run pytest -v
```
