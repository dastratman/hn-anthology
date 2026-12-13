"""Offline tests for SQLite schema, WAL mode, idempotent upserts, and resume queries."""

from __future__ import annotations

from hn_anthology.db import AnthologyDB, compute_cluster_key, utc_now_iso
from hn_anthology.models import (
    Candidate,
    ChapterSpec,
    CommentNode,
    FetchedStory,
    FilteredCandidate,
    SelectedFinalist,
    StandoutQuote,
    SummarizedStory,
    SynthesizedEntry,
)


def _sample_candidate(story_id: int) -> Candidate:
    return Candidate(
        story_id=story_id,
        title=f"Story {story_id}",
        url=f"https://example.com/{story_id}",
        normalized_url=f"https://example.com/{story_id}",
        domain="example.com",
        author="pg",
        points=500 + story_id,
        num_comments=120,
        created_at_i=1768435200,
        created_at_iso="2026-01-15T00:00:00Z",
        is_ask_hn=False,
        story_text=None,
        window_key="2026-01-01_2026-01-31",
        discovered_at=utc_now_iso(),
    )


def test_db_wal_mode_and_stage_resume_queries(tmp_db: AnthologyDB) -> None:
    mode = tmp_db.conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(mode).lower() == "wal"

    c1, c2 = _sample_candidate(101), _sample_candidate(102)
    tmp_db.upsert_candidates([c1, c2])
    tmp_db.upsert_candidates([c1])  # idempotent upsert
    assert len(tmp_db.get_candidates("2026-01-01_2026-01-31")) == 2

    # Filter only c1 -> c2 remains unfiltered
    tmp_db.upsert_filtered(
        [
            FilteredCandidate(
                story_id=101,
                timelessness_score=5,
                insight_density_score=4,
                composite_score=4.6,
                excluded=False,
                exclusion_reason="none",
                topic_tag="systems",
                rationale="Great essay.",
                dedupe_group=None,
                selected=False,
                final_rank=None,
                model_name="gemini-2.5-flash-lite",
                scored_at=utc_now_iso(),
            )
        ]
    )
    unfiltered = tmp_db.get_unfiltered_candidates("2026-01-01_2026-01-31")
    assert [c.story_id for c in unfiltered] == [102]

    tmp_db.mark_selected([SelectedFinalist(story_id=101, final_rank=1, dedupe_group="sys")])
    selected = tmp_db.get_selected_stories("2026-01-01_2026-01-31")
    assert [c.story_id for c, _ in selected] == [101]

    # Fetched round-trip
    fetched = FetchedStory(
        story_id=101,
        extraction_status="ok",
        extraction_note=None,
        http_status=200,
        final_url="https://example.com/101",
        article_text="Full article body.",
        article_word_count=3,
        comments=[
            CommentNode(id=999, by="alice", text="Insightful comment text here.", time=1, depth=1)
        ],
        comment_count=1,
        fetched_at=utc_now_iso(),
    )
    tmp_db.upsert_fetched(fetched)
    assert tmp_db.get_fetched_ids([101, 102]) == {101}
    loaded_fetched = tmp_db.get_fetched_map([101])[101]
    assert loaded_fetched.comments[0].by == "alice"

    # Summarized round-trip
    entry = SynthesizedEntry(
        read_original_verdict="Summary Sufficient",
        read_original_reason="All key points are captured cleanly in the summary.",
        summary_paragraphs=["Paragraph one with context.", "Paragraph two with evidence."],
        core_takeaways=["Takeaway one.", "Takeaway two.", "Takeaway three."],
        counterargument_steelman="Critics point out meaningful edge cases in distributed settings.",
        standout_quotes=[
            StandoutQuote(
                username="alice",
                quote="A sufficiently long verbatim quote from HN.",
                context="Context 1",
            ),
            StandoutQuote(
                username="bob",
                quote="Another sufficiently long verbatim quote here.",
                context="Context 2",
            ),
        ],
        theme_keywords=["systems", "craft"],
    )
    tmp_db.upsert_summarized(
        SummarizedStory(
            story_id=101,
            entry=entry,
            model_name="gemini-2.5-pro",
            prompt_version="v1",
            input_tokens=1000,
            output_tokens=500,
            cost_usd=0.00625,
            summarized_at=utc_now_iso(),
        )
    )
    assert tmp_db.get_summarized_ids([101, 102]) == {101}

    # Chapter caching by cluster_key
    key = compute_cluster_key([101], target_chapters=1)
    assert tmp_db.get_chapters(key) is None
    tmp_db.save_chapters(
        key,
        [
            ChapterSpec(
                chapter_number=1,
                title="Systems",
                subtitle="Deep technical lessons.",
                story_ids=[101],
            )
        ],
        model_name="gemini-2.5-flash",
    )
    loaded_chapters = tmp_db.get_chapters(key)
    assert loaded_chapters is not None
    assert loaded_chapters[0].story_ids == [101]

    # Single-quote summarized entry (after hallucinated quote stripping) reloads cleanly
    single_quote_entry = entry.model_copy(update={"standout_quotes": entry.standout_quotes[:1]})
    tmp_db.upsert_summarized(
        SummarizedStory(
            story_id=101,
            entry=single_quote_entry,
            model_name="gemini-3.8-flash",
            prompt_version="v1",
            input_tokens=1000,
            output_tokens=500,
            cost_usd=0.00625,
            summarized_at=utc_now_iso(),
        )
    )
    reloaded = tmp_db.get_summarized_map([101])[101]
    assert len(reloaded.entry.standout_quotes) == 1
