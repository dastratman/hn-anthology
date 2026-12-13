"""Offline tests for LLM scoring, dedupe, quotes, clustering repair, retries, and cost math."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
from google.genai import errors as genai_errors

from hn_anthology.db import utc_now_iso
from hn_anthology.llm import (
    HUMANIZED_PROMPT_VERSION,
    AnthologyLLM,
    GeminiGenerator,
    build_synthesis_prompt,
    estimate_humanize_cost,
    estimate_synthesis_cost,
    repair_chapters,
    repair_dedupe_selection,
    validate_standout_quotes,
)
from hn_anthology.models import (
    Candidate,
    ChapterSpec,
    CommentNode,
    FetchedStory,
    FilteredCandidate,
    HumanizedProse,
    ScoringBatchResponse,
    SelectedFinalist,
    StandoutQuote,
    SummarizedStory,
    SynthesizedEntry,
)
from tests.conftest import FakeStructuredGenerator


def _cand(story_id: int, points: int = 200) -> Candidate:
    return Candidate(
        story_id=story_id,
        title=f"Story {story_id}",
        url=f"https://example.com/{story_id}",
        normalized_url=f"https://example.com/{story_id}",
        domain="example.com",
        author="user",
        points=points,
        num_comments=80,
        created_at_i=1768435200,
        created_at_iso="2026-01-15T00:00:00Z",
        is_ask_hn=False,
        story_text=None,
        window_key="2026-01-01_2026-01-31",
        discovered_at=utc_now_iso(),
    )


def _filt(story_id: int, composite: float) -> FilteredCandidate:
    return FilteredCandidate(
        story_id=story_id,
        timelessness_score=4,
        insight_density_score=4,
        composite_score=composite,
        excluded=False,
        exclusion_reason="none",
        topic_tag="systems",
        rationale="Solid.",
        dedupe_group=None,
        selected=False,
        final_rank=None,
        model_name="gemini-2.5-flash-lite",
        scored_at=utc_now_iso(),
    )


def test_score_candidates_computes_composite_score(fake_llm: AnthologyLLM) -> None:
    cands = [_cand(1001), _cand(1004), _cand(1005)]
    scored, usage = fake_llm.score_candidates(cands)
    by_id = {s.story_id: s for s in scored}
    assert by_id[1001].composite_score == 5.0
    assert by_id[1004].composite_score == 4.6
    assert by_id[1005].excluded is True
    assert usage.cost_usd > 0


def test_repair_dedupe_selection_drops_invalid_dupes_and_backfills() -> None:
    pool = [
        (_cand(1, 500), _filt(1, 5.0)),
        (_cand(2, 400), _filt(2, 4.6)),
        (_cand(3, 300), _filt(3, 4.2)),
    ]
    raw = [
        SelectedFinalist(story_id=999, final_rank=1, dedupe_group="bogus"),
        SelectedFinalist(story_id=2, final_rank=2, dedupe_group="g1"),
        SelectedFinalist(story_id=2, final_rank=3, dedupe_group="g1-dup"),
    ]
    repaired = repair_dedupe_selection(raw, pool, target_limit=3)
    assert [r.story_id for r in repaired] == [2, 1, 3]
    assert [r.final_rank for r in repaired] == [1, 2, 3]


def test_validate_standout_quotes_strips_hallucinated_and_normalizes_casing() -> None:
    entry = SynthesizedEntry(
        read_original_verdict="Summary Sufficient",
        read_original_reason="Enough context is present in the summary.",
        summary_paragraphs=["First paragraph of summary.", "Second paragraph of summary."],
        core_takeaways=["One.", "Two.", "Three."],
        counterargument_steelman="A strong counterargument raised by seasoned engineers on HN.",
        standout_quotes=[
            StandoutQuote(
                username="alicedev", quote="A valid verbatim quote from AliceDev.", context="Real"
            ),
            StandoutQuote(
                username="ghost_user", quote="A hallucinated quote from nobody.", context="Fake"
            ),
        ],
        theme_keywords=["systems", "databases"],
    )
    cleaned, dropped = validate_standout_quotes(entry, {"alicedev": "AliceDev"})
    assert dropped == 1
    assert len(cleaned.standout_quotes) == 1
    assert cleaned.standout_quotes[0].username == "AliceDev"

    # Also normalizes casing when dropped == 0
    both_valid = entry.model_copy(
        update={
            "standout_quotes": [
                StandoutQuote(
                    username="alicedev",
                    quote="A valid verbatim quote from AliceDev.",
                    context="Real",
                ),
                StandoutQuote(
                    username="bobdev",
                    quote="A valid verbatim quote from BobDev.",
                    context="Real 2",
                ),
            ]
        }
    )
    normalized, dropped_zero = validate_standout_quotes(
        both_valid, {"alicedev": "AliceDev", "bobdev": "BobDev"}
    )
    assert dropped_zero == 0
    assert [q.username for q in normalized.standout_quotes] == ["AliceDev", "BobDev"]

    # Strips all quotes when there are no valid comment usernames
    stripped, dropped_all = validate_standout_quotes(entry, {})
    assert dropped_all == 2
    assert stripped.standout_quotes == []


def test_repair_chapters_fixes_missing_and_duplicate_story_ids() -> None:
    raw = [
        ChapterSpec(
            chapter_number=1,
            title="Ch A",
            subtitle="Subtitle for chapter A.",
            story_ids=[1, 2, 999],
        ),
        ChapterSpec(
            chapter_number=2, title="Ch B", subtitle="Subtitle for chapter B.", story_ids=[2]
        ),
    ]
    repaired = repair_chapters(raw, [1, 2, 3])
    all_ids = [sid for ch in repaired for sid in ch.story_ids]
    assert sorted(all_ids) == [1, 2, 3]
    assert len(all_ids) == 3
    assert [ch.chapter_number for ch in repaired] == list(range(1, len(repaired) + 1))


def test_estimate_synthesis_cost_math() -> None:
    c1, c2 = _cand(1), _cand(2)
    fetched = {
        1: FetchedStory(
            story_id=1,
            extraction_status="ok",
            extraction_note=None,
            http_status=200,
            final_url="https://example.com/1",
            article_text="word " * 800,
            article_word_count=800,
            comments=[CommentNode(id=10, by="u1", text="Comment body " * 10, time=1, depth=1)],
            comment_count=1,
            fetched_at=utc_now_iso(),
        ),
        2: FetchedStory(
            story_id=2,
            extraction_status="fallback_paywall",
            extraction_note="HTTP 403",
            http_status=403,
            final_url="https://example.com/2",
            article_text=None,
            article_word_count=0,
            comments=[],
            comment_count=0,
            fetched_at=utc_now_iso(),
        ),
    }
    est = estimate_synthesis_cost([c1, c2], fetched, cached_ids={1}, cluster_cached=False)
    assert est.total_stories == 2
    assert est.cached_stories == 1
    assert est.uncached_stories == 1
    assert est.est_output_tokens == 2_400
    assert est.est_synthesis_cost_usd > 0
    assert est.est_cluster_cost_usd > 0


def test_gemini_generator_retries_on_429() -> None:
    attempts = 0
    sleeps: list[float] = []

    class _FakeModels:
        def generate_content(
            self,
            *,
            model: str,
            contents: str,
            config: object,
        ) -> object:
            nonlocal attempts
            _ = (model, contents, config)
            attempts += 1
            if attempts == 1:
                raise genai_errors.APIError(429, {"error": {"message": "rate limited"}})
            return SimpleNamespace(
                parsed=ScoringBatchResponse(scores=[]),
                text='{"scores": []}',
                usage_metadata=SimpleNamespace(
                    prompt_token_count=100,
                    candidates_token_count=50,
                    thoughts_token_count=25,
                ),
            )

    class _FakeClient:
        @property
        def models(self) -> _FakeModels:
            return _FakeModels()

    gen = GeminiGenerator(
        client=_FakeClient(),
        sleep_fn=sleeps.append,
        max_attempts=3,
    )
    resp, usage = gen.generate_structured("gemini-3.5-flash-lite", "prompt", ScoringBatchResponse)
    assert resp.scores == []
    assert attempts == 2
    assert len(sleeps) == 1
    assert usage.input_tokens == 100
    assert usage.output_tokens == 75
    assert FakeStructuredGenerator().calls == []


def test_gemini_generator_retries_on_httpx_timeout() -> None:
    attempts = 0
    sleeps: list[float] = []

    class _FakeModels:
        def generate_content(
            self,
            *,
            model: str,
            contents: str,
            config: object,
        ) -> object:
            nonlocal attempts
            _ = (model, contents, config)
            attempts += 1
            if attempts == 1:
                raise httpx.ReadTimeout("timed out")
            return SimpleNamespace(
                parsed=ScoringBatchResponse(scores=[]),
                text='{"scores": []}',
                usage_metadata=SimpleNamespace(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    thoughts_token_count=0,
                ),
            )

    class _FakeClient:
        @property
        def models(self) -> _FakeModels:
            return _FakeModels()

    gen = GeminiGenerator(client=_FakeClient(), sleep_fn=sleeps.append, max_attempts=3)
    resp, _ = gen.generate_structured("gemini-3.5-flash-lite", "prompt", ScoringBatchResponse)
    assert resp.scores == []
    assert attempts == 2
    assert len(sleeps) == 1


def test_humanize_story_rewrites_prose_and_preserves_quotes_verbatim() -> None:
    cand = _cand(42)
    fetched = FetchedStory(
        story_id=42,
        extraction_status="ok",
        extraction_note="",
        http_status=200,
        final_url="https://example.com/42",
        article_text="Plain article body about database indexing and query planners.",
        article_word_count=9,
        comments=[],
        comment_count=0,
        fetched_at=utc_now_iso(),
    )
    assert "ZERO AI SLOP" in build_synthesis_prompt(cand, fetched)

    original_quote = StandoutQuote(
        username="RealDev",
        quote="We swapped the proprietary controller for two $5 boards and cut downtime to zero.",
        context="Field experience",
    )
    original_entry = SynthesizedEntry(
        read_original_verdict="Must-Read Original",
        read_original_reason="The piece showcases a crucial paradigm shift in hardware.",
        summary_paragraphs=[
            "This groundbreaking post delves into a robust landscape of embedded systems.",
            "Crucially, it serves as a testament to open hardware.",
        ],
        core_takeaways=[
            "Leveraging commodity chips is pivotal for resilience.",
            "Furthermore, wired buses remain crucial.",
            "Ultimately, lock-in is expensive.",
        ],
        counterargument_steelman=(
            "Additionally, commercial vendors boast certified compliance and warranties."
        ),
        standout_quotes=[original_quote],
        theme_keywords=["hardware", "systems"],
    )
    summary = SummarizedStory(
        story_id=42,
        entry=original_entry,
        model_name="gemini-3.8-flash",
        prompt_version="v1",
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.01,
        summarized_at=utc_now_iso(),
    )

    prose = HumanizedProse(
        read_original_reason="The schematics and wiring diagrams are worth reading directly.",
        summary_paragraphs=[
            "An SRE bought an abandoned 8-lane bowling alley and replaced its "
            "$120k scoring rack with $1,600 of ESP32 boards.",
            "Each lane sends pin sensor events to a Raspberry Pi running Redis "
            "and a browser-based display.",
        ],
        core_takeaways=[
            "Many closed industrial controllers wrap basic relay triggers in expensive enclosures.",
            "Wireless links speed up prototyping, but RS485 gives a reliable wired fallback.",
            "Low-volume niche markets stay expensive because few startups target them.",
        ],
        counterargument_steelman=(
            "Commercial vendors price in UL compliance, liability insurance, and "
            "weekend phone support for alley owners who cannot debug custom firmware."
        ),
    )
    llm = AnthologyLLM(FakeStructuredGenerator(responses={"humanized_prose": prose.model_dump()}))
    updated, usage = llm.humanize_story(cand, summary)
    assert updated.prompt_version == HUMANIZED_PROMPT_VERSION
    assert updated.entry.standout_quotes == [original_quote]
    assert updated.entry.read_original_verdict == "Must-Read Original"
    assert updated.entry.theme_keywords == ["hardware", "systems"]
    assert "ESP32" in updated.entry.summary_paragraphs[0]
    assert usage.input_tokens > 0
    assert updated.input_tokens == 100 + usage.input_tokens

    hum_est = estimate_humanize_cost([(cand, summary)], total_selected=5)
    assert hum_est.uncached_stories == 1
    assert hum_est.cached_stories == 4
    assert hum_est.est_total_cost_usd > 0
