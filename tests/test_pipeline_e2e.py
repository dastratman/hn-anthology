"""End-to-end offline pipeline test: full run + zero-API --rebuild-epub run."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx

from hn_anthology.cli import PipelineConfig, _confirm_synthesis_cost, run_pipeline
from hn_anthology.db import AnthologyDB
from hn_anthology.llm import AnthologyLLM
from tests.conftest import FakeStructuredGenerator


def test_confirm_synthesis_cost_guardrail() -> None:
    assert _confirm_synthesis_cost(uncached_count=0, limit=50, yes=False) is True
    assert _confirm_synthesis_cost(uncached_count=50, limit=50, yes=True) is True
    assert _confirm_synthesis_cost(uncached_count=5, limit=5, yes=False) is True
    assert _confirm_synthesis_cost(uncached_count=10, limit=50, yes=False, input_fn=lambda _: "y")
    assert (
        _confirm_synthesis_cost(uncached_count=10, limit=50, yes=False, input_fn=lambda _: "n")
        is False
    )


def test_pilot_to_full_run_does_not_poison_stage1a_cache(
    tmp_path: Path,
    mock_algolia_transport: tuple[httpx.MockTransport, list[str]],
    mock_firebase_transport: tuple[httpx.MockTransport, list[str]],
    mock_article_transport: tuple[httpx.MockTransport, list[str]],
) -> None:
    algolia_transport, algolia_urls = mock_algolia_transport
    firebase_transport, _ = mock_firebase_transport
    article_transport, _ = mock_article_transport

    db_path = tmp_path / "pilot_then_full.db"
    fake_llm = AnthologyLLM(FakeStructuredGenerator())

    # 1. Pilot run (limit=4 <= 10) populates pilot discovery only
    pilot_cfg = PipelineConfig(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        limit=4,
        yes=True,
        output_path=tmp_path / "pilot.epub",
        db_path=db_path,
        rebuild_epub=False,
        recluster=False,
        verbose=False,
    )
    with httpx.Client(transport=algolia_transport) as alg_client:
        run_pipeline(
            pilot_cfg,
            llm=fake_llm,
            algolia_client=alg_client,
            article_client=httpx.AsyncClient(transport=article_transport, follow_redirects=True),
            firebase_client=httpx.AsyncClient(transport=firebase_transport),
        )
    assert len(algolia_urls) > 0

    # 2. Full run (limit=50 > 10) on SAME window must re-run full Stage 1A discovery
    algolia_urls.clear()
    full_cfg = PipelineConfig(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        limit=50,
        yes=True,
        output_path=tmp_path / "full.epub",
        db_path=db_path,
        rebuild_epub=False,
        recluster=False,
        verbose=False,
    )
    with httpx.Client(transport=algolia_transport) as alg_client:
        run_pipeline(
            full_cfg,
            llm=fake_llm,
            algolia_client=alg_client,
            article_client=httpx.AsyncClient(transport=article_transport, follow_redirects=True),
            firebase_client=httpx.AsyncClient(transport=firebase_transport),
        )
    assert len(algolia_urls) > 0

    # 3. Second full run (resume) on SAME window MUST hit Stage 1A cache (0 Algolia calls)
    algolia_urls.clear()
    with httpx.Client(transport=algolia_transport) as alg_client:
        run_pipeline(
            full_cfg,
            llm=fake_llm,
            algolia_client=alg_client,
            article_client=httpx.AsyncClient(transport=article_transport, follow_redirects=True),
            firebase_client=httpx.AsyncClient(transport=firebase_transport),
        )
    assert len(algolia_urls) == 0


def test_pipeline_e2e_and_zero_cost_rebuild_epub(
    tmp_path: Path,
    mock_algolia_transport: tuple[httpx.MockTransport, list[str]],
    mock_firebase_transport: tuple[httpx.MockTransport, list[str]],
    mock_article_transport: tuple[httpx.MockTransport, list[str]],
) -> None:
    algolia_transport, algolia_urls = mock_algolia_transport
    firebase_transport, firebase_urls = mock_firebase_transport
    article_transport, article_urls = mock_article_transport

    fake_gen = FakeStructuredGenerator()
    fake_llm = AnthologyLLM(fake_gen)

    db_path = tmp_path / "anthology.db"
    epub_path = tmp_path / "pilot.epub"

    config = PipelineConfig(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        limit=4,
        yes=True,
        output_path=epub_path,
        db_path=db_path,
        rebuild_epub=False,
        recluster=False,
        verbose=False,
    )

    with httpx.Client(transport=algolia_transport) as alg_client:
        art_client = httpx.AsyncClient(transport=article_transport, follow_redirects=True)
        fb_client = httpx.AsyncClient(transport=firebase_transport)
        result = run_pipeline(
            config,
            llm=fake_llm,
            algolia_client=alg_client,
            article_client=art_client,
            firebase_client=fb_client,
        )

    assert result.output_path.exists()
    assert result.entries_count == 4
    assert result.chapters_count == 2
    assert result.fallback_count == 2  # 1003 paywall + 1004 PDF
    assert len(fake_gen.calls) > 0

    with AnthologyDB(db_path) as db:
        assert len(db.get_candidates("2026-01-01_2026-01-31")) == 5
        assert len(db.get_selected_stories("2026-01-01_2026-01-31")) == 4
        assert len(db.get_fetched_ids([1001, 1003, 1004, 2001])) == 4
        assert len(db.get_summarized_ids([1001, 1003, 1004, 2001])) == 4

    # Second run with --rebuild-epub: ZERO HTTP calls and ZERO LLM calls
    algolia_urls.clear()
    firebase_urls.clear()
    article_urls.clear()
    fake_gen.calls.clear()

    rebuilt_epub = tmp_path / "rebuilt.epub"
    rebuild_config = PipelineConfig(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        limit=4,
        yes=True,
        output_path=rebuilt_epub,
        db_path=db_path,
        rebuild_epub=True,
        recluster=False,
        verbose=False,
    )
    rebuild_result = run_pipeline(rebuild_config, llm=fake_llm)

    assert rebuild_result.output_path.exists()
    assert rebuild_result.entries_count == 4
    assert rebuild_result.chapters_count == 2
    assert len(algolia_urls) == 0
    assert len(firebase_urls) == 0
    assert len(article_urls) == 0
    assert len(fake_gen.calls) == 0
    assert rebuild_result.total_usage.cost_usd == 0.0
