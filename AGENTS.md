# AGENTS.md

This repo uses Matt Pocock's engineering skills (`.agents/skills/`), Addy Osmani's guard skills (`.agents/skills/`), Impeccable (`.agents/skills/impeccable/`), and the global EGM and Ponytail plugins.

## Commands
- Setup: `uv sync` (plus `npx --yes skills@latest experimental_install` for agent skills)
- Full check, run before calling work done: `uv run ruff check . ; uv run ruff format --check . ; uv run mypy src tests ; uv run pytest` (also wired in `mise.toml` as `mise run check`)
- One test: `uv run pytest tests/test_epub.py -k test_name`
- CLI pilot run: `uv run hn-anthology --limit 5 --output data/pilot.epub`

## Workflow rules
1. Phase gates: user-invoked skills (`/grill-with-docs`, `/to-spec`, `/to-tickets`, `/implement`, `/implement-spec`, `/egm:*`) end with a human approval. Stop and wait for sign-off before the next phase. Run skills in the default agent, not a read-only plan mode, because they write files.
2. Never commit directly to `main`. `/implement` runs on a feature branch; `/implement-spec` runs each ticket in its own worktree.
3. Before naming types, functions, tables, endpoints, or files, read `GLOSSARY.md` and `docs/adr/` (see `docs/agents/domain.md`).

## Design phase vs. Build phase
- Design phase (`/grill-with-docs`, `/to-spec`, `/to-tickets`, `/egm:*`): Ponytail off (say "stop ponytail" or "normal mode"). Do not compress specs, ADRs, or reviewer output.
- Build phase (`/implement`, `/implement-spec`, `/tdd`, `diagnosing-bugs`): Ponytail on (`/ponytail full`). Never cut validation, error handling, security, or tests for brevity.
- Mark deliberate shortcuts as: `// shortcut: <ceiling>, <when to upgrade>` (use `#` in Python, Shell, Terraform, YAML)

## UI work
- Read `DESIGN.md` and `PRODUCT.md` before changing UI. Use their tokens; do not add colors, fonts, sizes, radii, or shadows.
- Ponytail's smallest-diff rule does not cut UI states: hover, focus, loading, empty, error, and narrow-screen layouts are part of done.
- Before calling UI work done, open the running app in the browser, screenshot each changed screen at 360px and 1280px wide, and fix what you see. Then run `npx impeccable detect <dev server URL>`.

## Non-negotiables
- Do not claim tests, builds, or lint pass without running them in this turn and reading the output.
- Do not add lint or type suppressions (`eslint-disable`, `@ts-ignore`, `# noqa`, `# type: ignore`, `nolint`), skip tests, or use `git commit --no-verify` to get a green build. Fix the cause.
- Follow `CODING_STANDARDS.md` and `.github/PULL_REQUEST_TEMPLATE.md` when present.

## Agent skills

### Issue tracker

Local markdown files under `.scratch/<feature-slug>/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root, created lazily by `/domain-modeling`). See `docs/agents/domain.md`.
