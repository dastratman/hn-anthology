"""Offline tests for Stage 5 EPUB compilation, dark-mode CSS, and strict XML validation."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from hn_anthology.db import utc_now_iso
from hn_anthology.epub import (
    EpubValidationError,
    build_epub,
    validate_epub,
)
from hn_anthology.models import (
    Candidate,
    ChapterRenderData,
    EntryRenderData,
    ExtractionStatus,
    FetchedStory,
    StandoutQuote,
    SummarizedStory,
    SynthesizedEntry,
)


def _make_entry(
    story_id: int,
    title: str,
    status: ExtractionStatus,
    *,
    is_ask_hn: bool = False,
) -> EntryRenderData:
    cand = Candidate(
        story_id=story_id,
        title=title,
        url=None if is_ask_hn else f"https://example.com/{story_id}?a=1&b=2",
        normalized_url=None if is_ask_hn else f"https://example.com/{story_id}?a=1&b=2",
        domain="news.ycombinator.com" if is_ask_hn else "example.com",
        author="author",
        points=420,
        num_comments=130,
        created_at_i=1768435200,
        created_at_iso="2026-01-15T00:00:00Z",
        is_ask_hn=is_ask_hn,
        story_text=None,
        window_key="2026-01-01_2026-01-31",
        discovered_at=utc_now_iso(),
    )
    fetched = FetchedStory(
        story_id=story_id,
        extraction_status=status,
        extraction_note="HTTP 403" if status == "fallback_paywall" else None,
        http_status=403 if status == "fallback_paywall" else 200,
        final_url=cand.url,
        article_text="Body text" if status == "ok" else None,
        article_word_count=2 if status == "ok" else 0,
        comments=[],
        comment_count=0,
        fetched_at=utc_now_iso(),
    )
    synth = SummarizedStory(
        story_id=story_id,
        entry=SynthesizedEntry(
            read_original_verdict="Must-Read Original",
            read_original_reason="Original contains <script> & diagrams worth reading.",
            summary_paragraphs=[
                'Paragraph with ampersands R&D, <tags>, "quotes", and control char \x07.',
                "Second paragraph with Unicode — em-dash and naïve résumé.",
            ],
            core_takeaways=["Lesson A & B.", "Lesson <C>.", "Lesson D."],
            counterargument_steelman="Counterargument with & and 'single' quotes.",
            standout_quotes=[
                StandoutQuote(
                    username="Alice_1",
                    quote="Verbatim quote with <angle> & ampersand characters.",
                    context="War story context",
                ),
                StandoutQuote(
                    username="Bob_2",
                    quote="Second quote demonstrating dark-mode-safe blockquotes.",
                    context="Tradeoff note",
                ),
            ],
            theme_keywords=["systems", "testing"],
        ),
        model_name="gemini-2.5-pro",
        prompt_version="v1",
        input_tokens=500,
        output_tokens=200,
        cost_usd=0.002,
        summarized_at=utc_now_iso(),
    )
    return EntryRenderData(candidate=cand, fetched=fetched, summarized=synth)


def test_build_epub_passes_strict_validation_with_special_chars_and_fallbacks(
    tmp_path: Path,
) -> None:
    chapters = [
        ChapterRenderData(
            chapter_number=1,
            title="Systems & Craft <2026>",
            subtitle="Essays with tricky & XML characters.",
            entries=[
                _make_entry(101, "SQLite & WAL <Deep Dive>\x0b", "ok"),
                _make_entry(102, "Paywalled Essay on Scale", "fallback_paywall"),
                _make_entry(103, "Ask HN: Best Career Habits?", "ask_hn", is_ask_hn=True),
                _make_entry(104, "Show HN: Open Hardware", "self_post", is_ask_hn=False),
            ],
        )
    ]
    out_path = tmp_path / "test.epub"
    report = build_epub(
        chapters, start_date="2026-01-01", end_date="2026-01-31", output_path=out_path
    )

    assert report.xml_files_checked >= 6
    assert report.css_files_checked == 1
    assert report.internal_links_checked >= 4

    with zipfile.ZipFile(out_path, "r") as zf:
        assert "EPUB/cover.png" in zf.namelist()
        title_html = zf.read("EPUB/title.xhtml").decode("utf-8")
        assert "min read" in title_html
        entry_102 = zf.read("EPUB/entry_102.xhtml").decode("utf-8")
        assert "HN-Thread-Only Synthesis (Paywalled Article)" in entry_102
        assert "min read" in entry_102
        entry_103 = zf.read("EPUB/entry_103.xhtml").decode("utf-8")
        assert "Ask HN Discussion" in entry_103
        assert "The Prompt &amp; Context" in entry_103
        entry_104 = zf.read("EPUB/entry_104.xhtml").decode("utf-8")
        assert "HN Self-Post Discussion" in entry_104


def test_validate_epub_rejects_malformed_xml_with_unescaped_ampersand(tmp_path: Path) -> None:
    chapters = [
        ChapterRenderData(
            chapter_number=1,
            title="Chapter One",
            subtitle="Valid subtitle here.",
            entries=[_make_entry(201, "Clean Entry", "ok")],
        )
    ]
    valid_path = tmp_path / "valid.epub"
    build_epub(chapters, start_date="2026-01-01", end_date="2026-01-31", output_path=valid_path)

    broken_path = tmp_path / "broken.epub"
    with (
        zipfile.ZipFile(valid_path, "r") as src,
        zipfile.ZipFile(broken_path, "w") as dst,
    ):
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename.endswith("entry_201.xhtml"):
                data = data.replace(b"Clean Entry", b"Broken & Unescaped Entry")
            dst.writestr(info, data)

    with pytest.raises(EpubValidationError, match="XML syntax error"):
        validate_epub(broken_path)
