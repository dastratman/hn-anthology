"""Stages 1B, 1C, 3, and 4: Gemini LLM scoring, dedupe, synthesis, clustering, and cost math."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable, Sequence
from typing import Protocol, TypeVar

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from pydantic import BaseModel

from hn_anthology.db import utc_now_iso
from hn_anthology.models import (
    EXTRACTION_LABELS,
    MODEL_STAGE1_DEDUPE,
    MODEL_STAGE1_SCORE,
    MODEL_STAGE3_SYNTHESIS,
    MODEL_STAGE4_CLUSTER,
    PROMPT_VERSION,
    Candidate,
    ChapterSpec,
    ClusteringResponse,
    CommentNode,
    CostEstimate,
    DedupeSelectionResponse,
    FetchedStory,
    FilteredCandidate,
    HumanizedProse,
    ScoringBatchResponse,
    SelectedFinalist,
    StandoutQuote,
    SummarizedStory,
    SynthesizedEntry,
    TokenUsage,
    calculate_cost_usd,
    compute_composite_score,
    is_fallback_status,
)

logger = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)

SCORE_BATCH_SIZE = 20
MAX_ARTICLE_CHARS = 60_000
MAX_COMMENTS_CHARS = 50_000
EST_OUTPUT_TOKENS_PER_STORY = 2_400
EST_CLUSTER_INPUT_TOKENS = 4_000
EST_CLUSTER_OUTPUT_TOKENS = 1_500
SYNTHESIS_CONCURRENCY = 5
RETRYABLE_API_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
HUMANIZED_PROMPT_VERSION = PROMPT_VERSION

HUMANIZER_STYLE_RULES = (
    "PROSE STYLE (HUMAN-EDITED, ZERO AI SLOP):\n"
    "- Write plain, concrete, pleasant-to-read editorial prose for curious engineers. State what\n"
    "  happened instead of staging it.\n"
    "- Cut not-X-but-Y contrasts ('not just X, but Y', 'packaged not as X but as Y', 'rather than\n"
    "  simply') unless both halves add real information.\n"
    "- Cut one-line moralizing closers ('That is the real win', 'This cements a new paradigm',\n"
    "  'ignited profound philosophical reflection'). End on the concrete fact or consequence.\n"
    "- Cut fake-deep sayings ('at its core', 'what really matters', 'the architecture of'),\n"
    "  staged openers ('Here's the thing', 'Crucially', 'Ultimately'), and strawman hedges.\n"
    "- Cut forced triads, repeated sentence openings, dashes used as a universal connector, and\n"
    "  shallow '-ing' tack-ons (', marking...', ', underscoring...', ', highlighting...',\n"
    "  ', showcasing...', ', forcing...').\n"
    "- Avoid stock AI words: delve, robust, intricate, crucial, pivotal, landscape, tapestry,\n"
    "  testament, underscore, showcase, leverage, milestone, quietly, enduring, meaningful,\n"
    "  resonated widely, furthermore, additionally, astonishingly, exorbitant. Prefer plain verbs\n"
    "  (is, are, has, uses) over 'serves as', 'stands as', 'boasts', or 'leverages'.\n"
    "- Preserve every concrete number, technical term, name, date, caveat, and attribution.\n"
)


class StructuredGenerator(Protocol):
    """Protocol for structured JSON generation (implemented by GeminiService and test fakes)."""

    def generate_structured(
        self,
        model: str,
        prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, TokenUsage]: ...


def target_chapter_count(num_entries: int) -> int:
    """Scale target chapter count based on anthology size."""
    if num_entries < 4:
        return 1
    if num_entries <= 6:
        return 2
    if num_entries <= 15:
        return 3
    if num_entries <= 30:
        return 4
    return 5


def format_comment_tree(
    comments: Sequence[CommentNode], *, max_chars: int = MAX_COMMENTS_CHARS
) -> str:
    """Render pruned comment tree in upvote-ranked order with indentation."""
    lines: list[str] = []

    def _walk(nodes: Sequence[CommentNode]) -> None:
        for node in nodes:
            indent = "  " * (node.depth - 1)
            body = node.text.replace("\n", f"\n{indent}  ")
            lines.append(f"{indent}- [u/{node.by}]: {body}")
            if node.children:
                _walk(node.children)

    _walk(comments)
    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        rendered = rendered[:max_chars] + "\n[... discussion truncated for length ...]"
    return rendered or "(No qualifying comments available.)"


def collect_valid_usernames(comments: Sequence[CommentNode]) -> dict[str, str]:
    """Return mapping of lowercase username -> canonical HN username from comment tree."""
    mapping: dict[str, str] = {}

    def _walk(nodes: Sequence[CommentNode]) -> None:
        for node in nodes:
            mapping.setdefault(node.by.lower(), node.by)
            if node.children:
                _walk(node.children)

    _walk(comments)
    return mapping


def build_scoring_prompt(candidates: Sequence[Candidate]) -> str:
    payload = [
        {
            "story_id": c.story_id,
            "title": c.title,
            "domain": c.domain,
            "points": c.points,
            "num_comments": c.num_comments,
            "is_ask_hn": c.is_ask_hn,
        }
        for c in candidates
    ]
    return (
        'You are the chief editor of "Timeless Hacker News", an annual book anthology of essays,\n'
        "technical deep-dives, war stories, and Ask HN discussions valuable 5+ years later.\n\n"
        "Evaluate each Hacker News post below on two 1-5 scales:\n"
        "1. timelessness_score (1-5): Will a thoughtful reader still care about this in 5 years?\n"
        "   - 5: Enduring principles, deep craft, mental models, war stories, foundational work.\n"
        "   - 3: Interesting insights with moderate shelf life (2-4 years).\n"
        "   - 1: Ephemeral news, hype cycle, or dated announcement.\n"
        "2. insight_density_score (1-5): Density of practical, technical, or intellectual insight\n"
        "   likely in the article and its Hacker News discussion.\n\n"
        "EXPLICIT EXCLUSIONS (set excluded=true and pick the matching exclusion_reason):\n"
        "- breaking_news: current events, politics, outages, lawsuits, breaches without lessons\n"
        "- big_tech_drama: executive drama, layoffs, antitrust gossip, social-media controversies\n"
        "- obituary: deaths, memorials, tributes\n"
        "- funding_acquisition: VC rounds, IPOs, acquisitions, valuations\n"
        "- routine_release: routine software/hardware version bumps or product announcements\n"
        "- show_hn_promo: lightweight product promos without deep technical substance\n"
        "- low_signal: memes, clickbait, or shallow outrage bait\n\n"
        "Return strict JSON matching the schema for EVERY story_id provided.\n\n"
        f"Candidates:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def build_dedupe_prompt(
    pool: Sequence[tuple[Candidate, FilteredCandidate]], target_limit: int
) -> str:
    payload = [
        {
            "story_id": c.story_id,
            "title": c.title,
            "domain": c.domain,
            "topic_tag": f.topic_tag,
            "composite_score": f.composite_score,
            "points": c.points,
            "is_ask_hn": c.is_ask_hn,
            "rationale": f.rationale,
        }
        for c, f in pool
    ]
    return (
        'You are finalizing the table of contents for "Timeless Hacker News".\n'
        f"Below are {len(pool)} high-scoring finalist posts. Some posts cover overlapping topics,\n"
        "the same tool/event, or redundant angles.\n\n"
        "Task:\n"
        "1. Group posts covering substantially the same topic under a short `dedupe_group`.\n"
        "2. From each overlapping group, keep ONLY the single strongest, most timeless piece.\n"
        f"3. Select up to {target_limit} distinct, diverse winners ranked 1 (best) to "
        f"{target_limit}.\n"
        "   Include a mix of technical deep dives, craft/career essays, systems, and Ask HN\n"
        "   (aim for 4-6 strong Ask HN threads on full runs when available in the pool).\n\n"
        "Return strict JSON matching the schema. Every story_id must be from the provided list.\n\n"
        f"Finalists:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def build_synthesis_prompt(candidate: Candidate, fetched: FetchedStory) -> str:
    extraction_label = EXTRACTION_LABELS[fetched.extraction_status]
    if is_fallback_status(fetched.extraction_status):
        note = fetched.extraction_note or extraction_label
        source_block = (
            f"[ARTICLE UNAVAILABLE — {extraction_label}: {note}. "
            "Synthesize strictly from the Hacker News discussion below without inventing "
            "unverified article claims.]"
        )
    elif fetched.article_text:
        text = fetched.article_text
        if len(text) > MAX_ARTICLE_CHARS:
            text = text[:MAX_ARTICLE_CHARS] + "\n[... article truncated for length ...]"
        source_block = text
    else:
        source_block = "[No article body available; rely strictly on the HN discussion below.]"

    comments_block = format_comment_tree(fetched.comments, max_chars=MAX_COMMENTS_CHARS)
    created_date = candidate.created_at_iso[:10]

    return (
        'You are an editorial writer for "Timeless Hacker News", a curated e-book anthology.\n'
        "Distill a Hacker News post and its top-ranked community discussion into a\n"
        "high-signal, intellectually honest, enduring book entry.\n\n"
        "STORY METADATA:\n"
        f"- Title: {candidate.title}\n"
        f"- Domain: {candidate.domain}\n"
        f"- Date: {created_date}\n"
        f"- Points: {candidate.points} | Comments: {candidate.num_comments}\n"
        f"- Extraction Status: {fetched.extraction_status} ({extraction_label})\n\n"
        f"SOURCE CONTENT:\n{source_block}\n\n"
        "TOP-RANKED HACKER NEWS DISCUSSION (in official upvote-ranked order):\n"
        f"{comments_block}\n\n"
        "INSTRUCTIONS:\n"
        '1. read_original_verdict: Choose "Summary Sufficient" or "Must-Read Original", with a\n'
        '   crisp 1-sentence read_original_reason. Use "Must-Read Original" only when original\n'
        "   prose, diagrams, code listings, or depth genuinely cannot be replaced by a summary.\n"
        "2. summary_paragraphs: Write 2-4 clear, engaging paragraphs summarizing the core thesis,\n"
        "   evidence, and context of the article (or Ask HN prompt).\n"
        "   - CRITICAL: If Extraction Status is an HN-thread-only fallback, NEVER invent or\n"
        "     hallucinate article details not evidenced in the HN discussion. Explicitly\n"
        "     synthesize what the discussion reveals about the piece and its central ideas.\n"
        "3. core_takeaways: 3-5 sharp, non-generic takeaways capturing the HN collective wisdom\n"
        "   (practical engineering lessons, historical context, nuances, or mental models).\n"
        "4. counterargument_steelman: A tight 2-4 sentence paragraph presenting the strongest\n"
        "   counterargument, critique, or steelman raised by HN commenters.\n"
        "5. standout_quotes: Select 2-4 verbatim (or lightly trimmed with [...]) standout quotes\n"
        "   from the provided HN comments showing real war stories, expertise, or sharp wit.\n"
        "   - CRITICAL: Every `username` MUST exactly match an author username present in the\n"
        "     provided comments above. Do NOT fabricate quotes or usernames.\n"
        '6. theme_keywords: 2-4 concise thematic tags (e.g. "distributed systems", "craft").\n\n'
        f"{HUMANIZER_STYLE_RULES}\n"
        "Return strict JSON matching the schema."
    )


def build_humanize_prompt(candidate: Candidate, entry: SynthesizedEntry) -> str:
    payload = {
        "read_original_reason": entry.read_original_reason,
        "summary_paragraphs": entry.summary_paragraphs,
        "core_takeaways": entry.core_takeaways,
        "counterargument_steelman": entry.counterargument_steelman,
    }
    return (
        'You are a human copy editor polishing an entry for "Timeless Hacker News".\n'
        "Rewrite ONLY the provided prose fields so they read like a sharp, clear human editor\n"
        "wrote them—pleasant to read, concrete, varied in rhythm, and free of LLM slop.\n\n"
        f"Story title (for context, do not repeat as a heading): {candidate.title}\n"
        f"Read Original verdict (fixed): {entry.read_original_verdict}\n\n"
        f"{HUMANIZER_STYLE_RULES}\n"
        "WHAT TO PROTECT (STRICT):\n"
        "- Keep all facts, claims, numbers, technical terms, names, dates, caveats, and\n"
        "  attributions intact. Do NOT invent new details or soften/reverse any conclusion.\n"
        "- Keep the same paragraph count (2-4) and takeaway count (3-5), and keep\n"
        "  read_original_reason to one crisp sentence explaining the verdict.\n"
        "- Do NOT add chatbot filler, meta-commentary, or markdown bold labels on bullets.\n\n"
        "Return strict JSON matching the schema.\n\n"
        f"Draft to humanize:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def build_clustering_prompt(
    entries: Sequence[tuple[Candidate, SummarizedStory]], target_chapters: int
) -> str:
    payload = [
        {
            "story_id": cand.story_id,
            "title": cand.title,
            "domain": cand.domain,
            "theme_keywords": summ.entry.theme_keywords,
            "lead_summary": summ.entry.summary_paragraphs[0][:240],
        }
        for cand, summ in entries
    ]
    chapter_guidance = "5-6" if len(entries) > 30 else str(target_chapters)
    return (
        'You are the book editor organizing "Timeless Hacker News" into thematic chapters.\n'
        f"Group the {len(entries)} anthology entries below into {chapter_guidance} cohesive, "
        "well-titled chapters.\n\n"
        "Rules:\n"
        "- Every story_id from the input list MUST appear in exactly one chapter.\n"
        "- Give each chapter a concise, concrete magazine-quality title and a plain 1-sentence\n"
        "  subtitle (avoid cliches like 'navigating', 'landscape', 'delving', or 'enduring').\n"
        "- Order stories within each chapter for pleasant reading flow.\n\n"
        "Return strict JSON matching the schema.\n\n"
        f"Entries:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def estimate_synthesis_cost(
    selected: Sequence[Candidate],
    fetched_map: dict[int, FetchedStory],
    cached_ids: set[int],
    *,
    cluster_cached: bool,
) -> CostEstimate:
    """Compute pre-flight token and USD cost estimate for uncached Stage 3 (+ Stage 4)."""
    uncached = [c for c in selected if c.story_id not in cached_ids]
    est_input_tokens = 0
    for cand in uncached:
        fetched = fetched_map[cand.story_id]
        prompt = build_synthesis_prompt(cand, fetched)
        est_input_tokens += max(1, len(prompt) // 4)

    est_output_tokens = len(uncached) * EST_OUTPUT_TOKENS_PER_STORY
    est_synth_cost = calculate_cost_usd(MODEL_STAGE3_SYNTHESIS, est_input_tokens, est_output_tokens)
    est_cluster_cost = (
        0.0
        if cluster_cached
        else calculate_cost_usd(
            MODEL_STAGE4_CLUSTER, EST_CLUSTER_INPUT_TOKENS, EST_CLUSTER_OUTPUT_TOKENS
        )
    )
    return CostEstimate(
        model_name=MODEL_STAGE3_SYNTHESIS,
        total_stories=len(selected),
        cached_stories=len(selected) - len(uncached),
        uncached_stories=len(uncached),
        est_input_tokens=est_input_tokens,
        est_output_tokens=est_output_tokens,
        est_synthesis_cost_usd=est_synth_cost,
        est_cluster_cost_usd=est_cluster_cost,
    )


def estimate_humanize_cost(
    stories: Sequence[tuple[Candidate, SummarizedStory]],
    *,
    total_selected: int,
) -> CostEstimate:
    """Compute pre-flight token and USD cost estimate for the --humanize prose pass."""
    est_input_tokens = sum(
        max(1, len(build_humanize_prompt(cand, summ.entry)) // 4) for cand, summ in stories
    )
    est_output_tokens = len(stories) * 1_400
    est_cost = calculate_cost_usd(MODEL_STAGE4_CLUSTER, est_input_tokens, est_output_tokens)
    return CostEstimate(
        model_name=MODEL_STAGE4_CLUSTER,
        total_stories=total_selected,
        cached_stories=max(0, total_selected - len(stories)),
        uncached_stories=len(stories),
        est_input_tokens=est_input_tokens,
        est_output_tokens=est_output_tokens,
        est_synthesis_cost_usd=est_cost,
        est_cluster_cost_usd=0.0,
    )


def format_cost_estimate(estimate: CostEstimate, *, heading: str = "Stage 3 Synthesis") -> str:
    """Format the pre-flight cost estimate table for terminal output."""
    return (
        f"=== {heading} Cost Estimate ===\n"
        f"Model:                {estimate.model_name}\n"
        f"Stories to process:   {estimate.total_stories} "
        f"({estimate.cached_stories} cached, {estimate.uncached_stories} uncached)\n"
        f"Est. input tokens:    ~{estimate.est_input_tokens:,}\n"
        f"Est. output tokens:   ~{estimate.est_output_tokens:,} (incl. thinking)\n"
        f"Est. total cost:      ~${estimate.est_total_cost_usd:.2f} USD\n"
        "======================================="
    )


def repair_dedupe_selection(
    raw_selected: Sequence[SelectedFinalist],
    pool: Sequence[tuple[Candidate, FilteredCandidate]],
    target_limit: int,
) -> list[SelectedFinalist]:
    """Filter unknown/duplicate story IDs, truncate, and deterministically backfill."""
    valid_ids = {c.story_id for c, _ in pool}
    seen: set[int] = set()
    cleaned: list[SelectedFinalist] = []

    for item in sorted(raw_selected, key=lambda s: s.final_rank):
        if item.story_id not in valid_ids or item.story_id in seen:
            continue
        seen.add(item.story_id)
        cleaned.append(item)
        if len(cleaned) >= target_limit:
            break

    target_count = min(target_limit, len(pool))
    if len(cleaned) < target_count:
        sorted_pool = sorted(
            pool,
            key=lambda pair: (-pair[1].composite_score, -pair[0].points, pair[0].story_id),
        )
        for cand, filt in sorted_pool:
            if cand.story_id in seen:
                continue
            seen.add(cand.story_id)
            cleaned.append(
                SelectedFinalist(
                    story_id=cand.story_id,
                    final_rank=len(cleaned) + 1,
                    dedupe_group=filt.topic_tag[:60] or "backfill",
                )
            )
            if len(cleaned) >= target_count:
                break

    return [
        SelectedFinalist(
            story_id=item.story_id,
            final_rank=idx,
            dedupe_group=item.dedupe_group,
        )
        for idx, item in enumerate(cleaned, start=1)
    ]


def validate_standout_quotes(
    entry: SynthesizedEntry, valid_usernames: dict[str, str]
) -> tuple[SynthesizedEntry, int]:
    """Keep only quotes whose username exists in fetched comments, normalizing HN casing."""
    kept: list[StandoutQuote] = []
    dropped = 0
    for quote in entry.standout_quotes:
        canonical = valid_usernames.get(quote.username.strip().lower())
        if canonical is None:
            dropped += 1
            logger.warning(
                "Dropped standout quote with unverified HN username '%s'", quote.username
            )
            continue
        kept.append(StandoutQuote(username=canonical, quote=quote.quote, context=quote.context))

    return entry.model_copy(update={"standout_quotes": kept}), dropped


def repair_chapters(
    raw_chapters: Sequence[ChapterSpec], input_story_ids: Sequence[int]
) -> list[ChapterSpec]:
    """Ensure every input story_id appears exactly once across non-empty chapters."""
    valid_set = set(input_story_ids)
    seen: set[int] = set()
    repaired: list[ChapterSpec] = []

    for ch in raw_chapters:
        kept_ids: list[int] = []
        for sid in ch.story_ids:
            if sid in valid_set and sid not in seen:
                seen.add(sid)
                kept_ids.append(sid)
        if kept_ids:
            repaired.append(
                ChapterSpec(
                    chapter_number=len(repaired) + 1,
                    title=ch.title,
                    subtitle=ch.subtitle,
                    story_ids=kept_ids,
                )
            )

    missing = [sid for sid in input_story_ids if sid not in seen]
    if not repaired and missing:
        return [
            ChapterSpec(
                chapter_number=1,
                title="Timeless Hacker News",
                subtitle="Selected enduring essays and community discussions.",
                story_ids=list(missing),
            )
        ]

    for sid in missing:
        smallest = min(repaired, key=lambda c: len(c.story_ids))
        smallest.story_ids.append(sid)

    return [
        ChapterSpec(
            chapter_number=idx,
            title=ch.title,
            subtitle=ch.subtitle,
            story_ids=ch.story_ids,
        )
        for idx, ch in enumerate(repaired, start=1)
    ]


class _ModelsClientProtocol(Protocol):
    def generate_content(
        self,
        *,
        model: str,
        contents: str,
        config: genai_types.GenerateContentConfig,
    ) -> object: ...


class _GenAIClientProtocol(Protocol):
    @property
    def models(self) -> _ModelsClientProtocol: ...


class GeminiGenerator:
    """Official google-genai structured output client with retry/backoff and cost accounting."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        client: genai.Client | _GenAIClientProtocol | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        max_attempts: int = 4,
    ) -> None:
        self._client: genai.Client | _GenAIClientProtocol = client or genai.Client(api_key=api_key)
        self._sleep = sleep_fn or time.sleep
        self._max_attempts = max_attempts

    def generate_structured(
        self,
        model: str,
        prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, TokenUsage]:
        last_exc: Exception | None = None
        for attempt in range(self._max_attempts):
            try:
                response = self._client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=genai_types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                    ),
                )
                usage_meta = getattr(response, "usage_metadata", None)
                input_tokens = int(getattr(usage_meta, "prompt_token_count", 0) or 0)
                cand_tokens = int(getattr(usage_meta, "candidates_token_count", 0) or 0)
                thought_tokens = int(getattr(usage_meta, "thoughts_token_count", 0) or 0)
                output_tokens = cand_tokens + thought_tokens
                usage = TokenUsage(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=calculate_cost_usd(model, input_tokens, output_tokens),
                )

                parsed_obj = getattr(response, "parsed", None)
                if isinstance(parsed_obj, schema):
                    return parsed_obj, usage
                raw_text = getattr(response, "text", None)
                if not isinstance(raw_text, str) or not raw_text:
                    raise ValueError(f"Empty JSON response from {model}")
                return schema.model_validate_json(raw_text), usage
            except genai_errors.APIError as exc:
                last_exc = exc
                code = getattr(exc, "code", None)
                if code not in RETRYABLE_API_CODES or attempt + 1 >= self._max_attempts:
                    raise
                delay = min(16.0, (2.0**attempt) + random.uniform(0.1, 0.6))
                logger.warning(
                    "Gemini APIError %s on %s; retrying in %.1fs (%d/%d)",
                    code,
                    model,
                    delay,
                    attempt + 1,
                    self._max_attempts - 1,
                )
                self._sleep(delay)
            except (
                TimeoutError,
                ConnectionError,
                httpx.TimeoutException,
                httpx.TransportError,
            ) as exc:
                last_exc = exc
                if attempt + 1 >= self._max_attempts:
                    raise
                delay = min(16.0, (2.0**attempt) + random.uniform(0.1, 0.6))
                logger.warning(
                    "Transient network error on %s (%s); retrying in %.1fs (%d/%d)",
                    model,
                    type(exc).__name__,
                    delay,
                    attempt + 1,
                    self._max_attempts - 1,
                )
                self._sleep(delay)
        assert last_exc is not None
        raise last_exc


class AnthologyLLM:
    """High-level LLM orchestration for Stages 1B, 1C, 3, and 4."""

    def __init__(self, generator: StructuredGenerator) -> None:
        self._gen = generator

    def score_candidates(
        self,
        candidates: Sequence[Candidate],
        *,
        batch_size: int = SCORE_BATCH_SIZE,
        on_batch_scored: Callable[[list[FilteredCandidate]], None] | None = None,
    ) -> tuple[list[FilteredCandidate], TokenUsage]:
        results: list[FilteredCandidate] = []
        total_usage = TokenUsage()
        now = utc_now_iso()

        for offset in range(0, len(candidates), batch_size):
            batch = candidates[offset : offset + batch_size]
            valid_ids = {c.story_id for c in batch}
            prompt = build_scoring_prompt(batch)
            resp, usage = self._gen.generate_structured(
                MODEL_STAGE1_SCORE, prompt, ScoringBatchResponse
            )
            total_usage = total_usage + usage
            seen: set[int] = set()
            batch_results: list[FilteredCandidate] = []
            for item in resp.scores:
                if item.story_id not in valid_ids or item.story_id in seen:
                    continue
                seen.add(item.story_id)
                batch_results.append(
                    FilteredCandidate(
                        story_id=item.story_id,
                        timelessness_score=item.timelessness_score,
                        insight_density_score=item.insight_density_score,
                        composite_score=compute_composite_score(
                            item.timelessness_score, item.insight_density_score
                        ),
                        excluded=item.excluded,
                        exclusion_reason=item.exclusion_reason,
                        topic_tag=item.topic_tag,
                        rationale=item.rationale,
                        dedupe_group=None,
                        selected=False,
                        final_rank=None,
                        model_name=MODEL_STAGE1_SCORE,
                        scored_at=now,
                    )
                )
            if batch_results:
                if on_batch_scored is not None:
                    on_batch_scored(batch_results)
                results.extend(batch_results)
            missing = valid_ids - seen
            if missing:
                logger.warning(
                    "Stage 1B batch omitted %d candidate IDs: %s",
                    len(missing),
                    sorted(missing),
                )
        return results, total_usage

    def dedupe_and_select(
        self,
        pool: Sequence[tuple[Candidate, FilteredCandidate]],
        target_limit: int,
    ) -> tuple[list[SelectedFinalist], TokenUsage]:
        if not pool:
            return [], TokenUsage()
        prompt = build_dedupe_prompt(pool, target_limit)
        resp, usage = self._gen.generate_structured(
            MODEL_STAGE1_DEDUPE, prompt, DedupeSelectionResponse
        )
        repaired = repair_dedupe_selection(resp.selected, pool, target_limit)
        return repaired, usage

    def synthesize_story(
        self,
        candidate: Candidate,
        fetched: FetchedStory,
    ) -> tuple[SummarizedStory, TokenUsage]:
        prompt = build_synthesis_prompt(candidate, fetched)
        valid_usernames = collect_valid_usernames(fetched.comments)
        total_usage = TokenUsage()

        for attempt in range(2):
            raw_entry, usage = self._gen.generate_structured(
                MODEL_STAGE3_SYNTHESIS, prompt, SynthesizedEntry
            )
            total_usage = total_usage + usage
            cleaned_entry, _ = validate_standout_quotes(raw_entry, valid_usernames)
            if cleaned_entry.standout_quotes or not valid_usernames:
                break
            if attempt == 0:
                logger.warning(
                    "Story %d had 0 verified standout quotes; retrying synthesis once",
                    candidate.story_id,
                )

        summary = SummarizedStory(
            story_id=candidate.story_id,
            entry=cleaned_entry,
            model_name=MODEL_STAGE3_SYNTHESIS,
            prompt_version=PROMPT_VERSION,
            input_tokens=total_usage.input_tokens,
            output_tokens=total_usage.output_tokens,
            cost_usd=total_usage.cost_usd,
            summarized_at=utc_now_iso(),
        )
        return summary, total_usage

    async def synthesize_stories(
        self,
        stories: Sequence[tuple[Candidate, FetchedStory]],
        *,
        on_synthesized: Callable[[SummarizedStory], None] | None = None,
    ) -> tuple[list[SummarizedStory], TokenUsage]:
        sem = asyncio.Semaphore(SYNTHESIS_CONCURRENCY)

        async def _run_one(
            cand: Candidate, fetched: FetchedStory
        ) -> tuple[SummarizedStory, TokenUsage]:
            async with sem:
                return await asyncio.to_thread(self.synthesize_story, cand, fetched)

        tasks = [asyncio.create_task(_run_one(cand, fetched)) for cand, fetched in stories]
        results: list[SummarizedStory] = []
        total_usage = TokenUsage()
        for task in asyncio.as_completed(tasks):
            summary, usage = await task
            total_usage = total_usage + usage
            if on_synthesized is not None:
                on_synthesized(summary)
            results.append(summary)
        return results, total_usage

    def humanize_story(
        self,
        candidate: Candidate,
        summary: SummarizedStory,
    ) -> tuple[SummarizedStory, TokenUsage]:
        prompt = build_humanize_prompt(candidate, summary.entry)
        prose, usage = self._gen.generate_structured(MODEL_STAGE4_CLUSTER, prompt, HumanizedProse)
        updated_entry = summary.entry.model_copy(
            update={
                "read_original_reason": prose.read_original_reason,
                "summary_paragraphs": prose.summary_paragraphs,
                "core_takeaways": prose.core_takeaways,
                "counterargument_steelman": prose.counterargument_steelman,
            }
        )
        updated = SummarizedStory(
            story_id=summary.story_id,
            entry=updated_entry,
            model_name=MODEL_STAGE4_CLUSTER,
            prompt_version=HUMANIZED_PROMPT_VERSION,
            input_tokens=summary.input_tokens + usage.input_tokens,
            output_tokens=summary.output_tokens + usage.output_tokens,
            cost_usd=round(summary.cost_usd + usage.cost_usd, 6),
            summarized_at=utc_now_iso(),
        )
        return updated, usage

    async def humanize_stories(
        self,
        stories: Sequence[tuple[Candidate, SummarizedStory]],
        *,
        on_humanized: Callable[[SummarizedStory], None] | None = None,
    ) -> tuple[list[SummarizedStory], TokenUsage]:
        sem = asyncio.Semaphore(SYNTHESIS_CONCURRENCY)

        async def _run_one(
            cand: Candidate, summary: SummarizedStory
        ) -> tuple[SummarizedStory, TokenUsage]:
            async with sem:
                return await asyncio.to_thread(self.humanize_story, cand, summary)

        tasks = [asyncio.create_task(_run_one(cand, summary)) for cand, summary in stories]
        results: list[SummarizedStory] = []
        total_usage = TokenUsage()
        try:
            for task in asyncio.as_completed(tasks):
                updated, usage = await task
                total_usage = total_usage + usage
                if on_humanized is not None:
                    on_humanized(updated)
                results.append(updated)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
        return results, total_usage

    def cluster_stories(
        self,
        entries: Sequence[tuple[Candidate, SummarizedStory]],
        target_chapters: int,
    ) -> tuple[list[ChapterSpec], TokenUsage]:
        input_ids = [cand.story_id for cand, _ in entries]
        prompt = build_clustering_prompt(entries, target_chapters)
        resp, usage = self._gen.generate_structured(
            MODEL_STAGE4_CLUSTER, prompt, ClusteringResponse
        )
        repaired = repair_chapters(resp.chapters, input_ids)
        return repaired, usage
