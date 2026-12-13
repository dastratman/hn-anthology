"""CLI entrypoint and resumable pipeline orchestrator for hn-anthology."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

from hn_anthology.algolia import discover_candidates
from hn_anthology.db import AnthologyDB, compute_cluster_key
from hn_anthology.epub import ValidationReport, build_epub
from hn_anthology.fetcher import fetch_stories
from hn_anthology.llm import (
    HUMANIZED_PROMPT_VERSION,
    AnthologyLLM,
    GeminiGenerator,
    estimate_humanize_cost,
    estimate_synthesis_cost,
    format_cost_estimate,
    target_chapter_count,
)
from hn_anthology.models import (
    MODEL_STAGE4_CLUSTER,
    Candidate,
    ChapterRenderData,
    ChapterSpec,
    EntryRenderData,
    FetchedStory,
    FilteredCandidate,
    SummarizedStory,
    TokenUsage,
    is_fallback_status,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineConfig:
    start_date: date
    end_date: date
    limit: int
    yes: bool
    output_path: Path
    db_path: Path
    rebuild_epub: bool
    recluster: bool
    verbose: bool
    humanize: bool = False


@dataclass(frozen=True)
class PipelineResult:
    output_path: Path
    validation: ValidationReport
    chapters_count: int
    entries_count: int
    fallback_count: int
    total_usage: TokenUsage


def _parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid ISO date '{value}'; expected YYYY-MM-DD"
        ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hn-anthology",
        description="Compile timeless Hacker News discussions into a Kindle-ready EPUB anthology.",
    )
    parser.add_argument(
        "--start",
        type=_parse_iso_date,
        default=None,
        help="Inclusive start date (YYYY-MM-DD). Defaults to 12 months before --end.",
    )
    parser.add_argument(
        "--end",
        type=_parse_iso_date,
        default=None,
        help="Inclusive end date (YYYY-MM-DD). Defaults to today (UTC).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Target number of anthology entries (<=10 activates pilot scoping). Default: 50.",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip interactive cost confirmation prompt before Stage 3 synthesis.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output .epub path. Defaults to data/hn-anthology-{start}_{end}.epub.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("data/hn_anthology.db"),
        help="Local SQLite cache database path. Default: data/hn_anthology.db.",
    )
    parser.add_argument(
        "--rebuild-epub",
        action="store_true",
        help="Skip Stages 1-3 and recompile the EPUB from cached SQLite entries.",
    )
    parser.add_argument(
        "--recluster",
        action="store_true",
        help="Force re-running Stage 4 thematic clustering even if cached.",
    )
    parser.add_argument(
        "--humanize",
        action="store_true",
        help="Run a blader/humanizer prose polish pass on cached entries before building EPUB.",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable DEBUG logging to stderr.",
    )
    return parser


def parse_config(argv: Sequence[str] | None = None) -> PipelineConfig:
    parser = build_parser()
    args = parser.parse_args(argv)

    end_date: date = args.end or datetime.now(UTC).date()
    start_date: date = args.start or (end_date - timedelta(days=365))

    if start_date > end_date:
        parser.error(f"--start ({start_date}) must be <= --end ({end_date})")
    if args.limit < 1:
        parser.error("--limit must be >= 1")

    output_path: Path = args.output or Path(
        f"data/hn-anthology-{start_date.isoformat()}_{end_date.isoformat()}.epub"
    )
    return PipelineConfig(
        start_date=start_date,
        end_date=end_date,
        limit=args.limit,
        yes=bool(args.yes),
        output_path=output_path,
        db_path=args.db,
        rebuild_epub=bool(args.rebuild_epub),
        recluster=bool(args.recluster),
        verbose=bool(args.verbose),
        humanize=bool(args.humanize),
    )


def _select_eligible_pool(
    filtered_rows: Sequence[tuple[Candidate, FilteredCandidate]], limit: int
) -> list[tuple[Candidate, FilteredCandidate]]:
    passing = [
        (c, f)
        for c, f in filtered_rows
        if not f.excluded and f.timelessness_score >= 3 and f.insight_density_score >= 3
    ]
    if len(passing) < limit:
        passing = [(c, f) for c, f in filtered_rows if not f.excluded and f.timelessness_score >= 2]
    if len(passing) < limit:
        passing = list(filtered_rows)

    passing.sort(key=lambda pair: (-pair[1].composite_score, -pair[0].points, pair[0].story_id))
    pool_size = (
        min(len(passing), limit * 3)
        if limit <= 10
        else min(len(passing), max(80, int(limit * 1.6)))
    )
    top_pool = passing[:pool_size]
    if limit > 10:
        ask_floor = max(6, int(limit * 0.15))
        present_ids = {c.story_id for c, _ in top_pool}
        present_ask = sum(1 for c, _ in top_pool if c.is_ask_hn)
        if present_ask < ask_floor:
            extra_ask = [
                pair
                for pair in passing[pool_size:]
                if pair[0].is_ask_hn and pair[0].story_id not in present_ids
            ][: ask_floor - present_ask]
            if extra_ask:
                non_ask_indices = [i for i, (c, _) in enumerate(top_pool) if not c.is_ask_hn]
                for item in extra_ask:
                    if non_ask_indices:
                        top_pool[non_ask_indices.pop()] = item
    return top_pool


def _confirm_synthesis_cost(
    *,
    uncached_count: int,
    limit: int,
    yes: bool,
    input_fn: object = None,
) -> bool:
    if uncached_count == 0 or yes:
        return True
    if limit <= 5 and uncached_count <= 5:
        return True
    if input_fn is None and not sys.stdin.isatty():
        print(
            f"Error: Non-interactive stdin detected with {uncached_count} uncached synthesis "
            "calls. Re-run with --yes to proceed.",
            file=sys.stderr,
        )
        return False
    prompt_callable = input_fn if callable(input_fn) else input
    try:
        answer = str(prompt_callable("Proceed with synthesis? [y/N]: ")).strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def _build_render_chapters(
    chapter_specs: Sequence[ChapterSpec],
    candidates_by_id: dict[int, Candidate],
    fetched_map: dict[int, FetchedStory],
    summarized_map: dict[int, SummarizedStory],
) -> list[ChapterRenderData]:
    chapters: list[ChapterRenderData] = []
    for spec in chapter_specs:
        entries: list[EntryRenderData] = []
        for sid in spec.story_ids:
            if sid in candidates_by_id and sid in fetched_map and sid in summarized_map:
                entries.append(
                    EntryRenderData(
                        candidate=candidates_by_id[sid],
                        fetched=fetched_map[sid],
                        summarized=summarized_map[sid],
                    )
                )
        if entries:
            chapters.append(
                ChapterRenderData(
                    chapter_number=spec.chapter_number,
                    title=spec.title,
                    subtitle=spec.subtitle,
                    entries=entries,
                )
            )
    return chapters


def run_pipeline(
    config: PipelineConfig,
    *,
    llm: AnthologyLLM | None = None,
    algolia_client: httpx.Client | None = None,
    article_client: httpx.AsyncClient | None = None,
    firebase_client: httpx.AsyncClient | None = None,
) -> PipelineResult:
    """Execute the full resumable HN anthology pipeline."""
    load_dotenv(override=False)

    llm_instance = llm

    def _get_llm() -> AnthologyLLM:
        nonlocal llm_instance
        if llm_instance is None:
            api_key = os.environ.get("GEMINI_API_KEY")
            if not api_key:
                raise RuntimeError(
                    "GEMINI_API_KEY is required for uncached LLM stages. "
                    "Set it in .env or environment variables."
                )
            llm_instance = AnthologyLLM(GeminiGenerator(api_key=api_key))
        return llm_instance

    window_key = f"{config.start_date.isoformat()}_{config.end_date.isoformat()}"
    pilot_mode = config.limit <= 10
    total_usage = TokenUsage()

    with AnthologyDB(config.db_path) as db:
        run_id = db.start_run(
            start_date=config.start_date.isoformat(),
            end_date=config.end_date.isoformat(),
            target_limit=config.limit,
            pilot_mode=pilot_mode,
            output_path=config.output_path,
        )

        if config.rebuild_epub:
            selected_candidates = db.get_rebuild_candidates(window_key)
            if not selected_candidates:
                raise RuntimeError(
                    f"No cached summarized stories found in {config.db_path} for --rebuild-epub."
                )
            story_ids = [c.story_id for c in selected_candidates]
            fetched_map = db.get_fetched_map(story_ids)
            summarized_map = db.get_summarized_map(story_ids)
        else:
            # Stage 1A: Algolia discovery (cached per window_key; full runs never reuse pilot cache)
            candidates = db.get_candidates(window_key)
            cache_valid = bool(candidates) and (pilot_mode or db.has_full_discovery(window_key))
            if not cache_valid:
                candidates = discover_candidates(
                    config.start_date,
                    config.end_date,
                    limit=config.limit,
                    client=algolia_client,
                )
                db.upsert_candidates(candidates)
                db.record_discovery(window_key, is_full=not pilot_mode)
                candidates = db.get_candidates(window_key)
            else:
                logger.info(
                    "Stage 1A cache hit: %d candidates for window %s",
                    len(candidates),
                    window_key,
                )

            if not candidates:
                raise RuntimeError(
                    f"No HN candidates found for window {window_key} with >=40 comments."
                )

            # Stage 1B: Timelessness & insight scoring (persisted per batch for resume)
            unfiltered = db.get_unfiltered_candidates(window_key)
            if unfiltered:
                logger.info("Stage 1B scoring %d uncached candidates...", len(unfiltered))
                _, score_usage = _get_llm().score_candidates(
                    unfiltered, on_batch_scored=db.upsert_filtered
                )
                total_usage = total_usage + score_usage

            filtered_rows = db.get_filtered_for_window(window_key)
            eligible_pool = _select_eligible_pool(filtered_rows, config.limit)
            target_count = min(config.limit, len(eligible_pool))
            if target_count == 0:
                raise RuntimeError(
                    f"No scored candidates available for selection in window {window_key}."
                )

            # Stage 1C: Topic dedupe & finalist selection
            existing_selected = db.get_selected_stories(window_key)
            if len(existing_selected) != target_count:
                logger.info(
                    "Stage 1C deduplicating %d finalists -> top %d...",
                    len(eligible_pool),
                    target_count,
                )
                db.reset_window_selection(window_key)
                selections, dedupe_usage = _get_llm().dedupe_and_select(eligible_pool, target_count)
                total_usage = total_usage + dedupe_usage
                db.mark_selected(selections)
                existing_selected = db.get_selected_stories(window_key)

            selected_candidates = [c for c, _ in existing_selected]
            story_ids = [c.story_id for c in selected_candidates]

            # Stage 2: Article & Firebase comment fetching
            fetched_ids = db.get_fetched_ids(story_ids)
            to_fetch = [c for c in selected_candidates if c.story_id not in fetched_ids]
            if to_fetch:
                logger.info("Stage 2 fetching %d uncached stories...", len(to_fetch))
                asyncio.run(
                    fetch_stories(
                        to_fetch,
                        article_client=article_client,
                        firebase_client=firebase_client,
                        on_fetched=db.upsert_fetched,
                    )
                )
            fetched_map = db.get_fetched_map(story_ids)

            # Stage 3: Pre-flight cost guardrail & synthesis
            summarized_ids = db.get_summarized_ids(story_ids)
            n_chapters = target_chapter_count(len(story_ids))
            cluster_key = compute_cluster_key(story_ids, n_chapters)
            cluster_cached = (not config.recluster) and (db.get_chapters(cluster_key) is not None)

            estimate = estimate_synthesis_cost(
                selected_candidates,
                fetched_map,
                summarized_ids,
                cluster_cached=cluster_cached,
            )
            print(format_cost_estimate(estimate))

            if not _confirm_synthesis_cost(
                uncached_count=estimate.uncached_stories,
                limit=config.limit,
                yes=config.yes,
            ):
                raise SystemExit(2)

            to_synthesize = [
                (c, fetched_map[c.story_id])
                for c in selected_candidates
                if c.story_id not in summarized_ids
            ]
            if to_synthesize:
                logger.info("Stage 3 synthesizing %d uncached stories...", len(to_synthesize))
                _, synth_usage = asyncio.run(
                    _get_llm().synthesize_stories(
                        to_synthesize,
                        on_synthesized=db.upsert_summarized,
                    )
                )
                total_usage = total_usage + synth_usage

            summarized_map = db.get_summarized_map(story_ids)

        # Optional prose humanization pass (preserves verbatim quotes mechanically)
        if config.humanize:
            to_humanize = [
                (c, summarized_map[c.story_id])
                for c in selected_candidates
                if c.story_id in summarized_map
                and summarized_map[c.story_id].prompt_version != HUMANIZED_PROMPT_VERSION
            ]
            if to_humanize:
                hum_estimate = estimate_humanize_cost(
                    to_humanize,
                    total_selected=len(selected_candidates),
                )
                print(format_cost_estimate(hum_estimate, heading="Prose Humanization"))
                if not _confirm_synthesis_cost(
                    uncached_count=hum_estimate.uncached_stories,
                    limit=config.limit,
                    yes=config.yes,
                ):
                    raise SystemExit(2)
                logger.info("Humanizing prose for %d entries...", len(to_humanize))
                _, hum_usage = asyncio.run(
                    _get_llm().humanize_stories(
                        to_humanize,
                        on_humanized=db.upsert_summarized,
                    )
                )
                total_usage = total_usage + hum_usage
                summarized_map = db.get_summarized_map(story_ids)

        # Stage 4: Thematic clustering
        valid_candidates = [
            c
            for c in selected_candidates
            if c.story_id in fetched_map and c.story_id in summarized_map
        ]
        if not valid_candidates:
            raise RuntimeError("No valid fetched & summarized entries available to compile EPUB.")
        valid_ids = [c.story_id for c in valid_candidates]
        n_chapters = target_chapter_count(len(valid_ids))
        cluster_key = compute_cluster_key(valid_ids, n_chapters)

        chapter_specs = None if config.recluster else db.get_chapters(cluster_key)
        if chapter_specs is None:
            logger.info(
                "Stage 4 clustering %d entries into %d chapters...",
                len(valid_candidates),
                n_chapters,
            )
            chapter_specs, cluster_usage = _get_llm().cluster_stories(
                [(c, summarized_map[c.story_id]) for c in valid_candidates],
                target_chapters=n_chapters,
            )
            total_usage = total_usage + cluster_usage
            db.save_chapters(cluster_key, chapter_specs, MODEL_STAGE4_CLUSTER)

        # Stage 5: EPUB compilation & strict validation
        candidates_by_id = {c.story_id: c for c in valid_candidates}
        render_chapters = _build_render_chapters(
            chapter_specs, candidates_by_id, fetched_map, summarized_map
        )
        validation = build_epub(
            render_chapters,
            start_date=config.start_date.isoformat(),
            end_date=config.end_date.isoformat(),
            output_path=config.output_path,
        )

        db.finish_run(run_id, total_usage.cost_usd)

    fallback_count = sum(
        1
        for ch in render_chapters
        for e in ch.entries
        if is_fallback_status(e.fetched.extraction_status)
    )
    entries_count = sum(len(ch.entries) for ch in render_chapters)
    return PipelineResult(
        output_path=config.output_path,
        validation=validation,
        chapters_count=len(render_chapters),
        entries_count=entries_count,
        fallback_count=fallback_count,
        total_usage=total_usage,
    )


def main(argv: Sequence[str] | None = None) -> int:
    config = parse_config(argv)
    logging.basicConfig(
        level=logging.DEBUG if config.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if not config.verbose:
        for noisy in ("httpx", "httpcore", "google_genai", "google.genai", "urllib3"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        result = run_pipeline(config)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    except Exception as exc:
        logger.error("Pipeline failed: %s", exc)
        return 1

    print(
        f"EPUB generated: {result.output_path} "
        f"({result.validation.size_bytes:,} bytes, "
        f"{result.chapters_count} chapters, {result.entries_count} entries, "
        f"{result.fallback_count} HN-thread-only fallbacks)\n"
        f"Validation: OK ({result.validation.xml_files_checked} XML/XHTML files, "
        f"{result.validation.css_files_checked} CSS files, "
        f"{result.validation.internal_links_checked} internal links checked)\n"
        f"Run API usage: {result.total_usage.input_tokens:,} input tokens, "
        f"{result.total_usage.output_tokens:,} output tokens, "
        f"${result.total_usage.cost_usd:.4f} USD"
    )
    return 0
