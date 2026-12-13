"""Offline tests for Stage 1A Algolia discovery, slicing, URL normalization, and dedupe."""

from __future__ import annotations

from datetime import date

import httpx

from hn_anthology.algolia import (
    apply_pilot_cap,
    deduplicate_candidates,
    discover_candidates,
    normalize_url,
    slice_date_range_by_month,
)
from hn_anthology.models import Candidate


def _make_candidate(
    story_id: int,
    *,
    url: str | None = "https://example.com/post",
    points: int = 100,
    num_comments: int = 50,
    is_ask_hn: bool = False,
) -> Candidate:
    norm_url, domain = normalize_url(url)
    return Candidate(
        story_id=story_id,
        title=f"Story {story_id}",
        url=url,
        normalized_url=norm_url,
        domain=domain,
        author="author",
        points=points,
        num_comments=num_comments,
        created_at_i=1768435200,
        created_at_iso="2026-01-15T00:00:00Z",
        is_ask_hn=is_ask_hn,
        story_text=None,
        window_key="2026-01-01_2026-01-31",
        discovered_at="2026-01-31T00:00:00+00:00",
    )


def test_slice_date_range_across_year_and_leap_year() -> None:
    slices = slice_date_range_by_month(date(2023, 12, 15), date(2024, 3, 5))
    assert len(slices) == 4
    # Feb 2024 is a leap year (29 days: Feb 1 00:00:00Z to Feb 29 23:59:59Z)
    feb_start, feb_end = slices[2]
    assert (feb_end - feb_start) == (29 * 86400 - 1)


def test_slice_date_range_pilot_mode_limits_to_two_recent_months() -> None:
    full_slices = slice_date_range_by_month(date(2025, 1, 1), date(2025, 12, 31))
    pilot_slices = slice_date_range_by_month(date(2025, 1, 1), date(2025, 12, 31), pilot_mode=True)
    assert len(full_slices) == 12
    assert len(pilot_slices) == 2
    assert pilot_slices == full_slices[-2:]


def test_normalize_url_strips_tracking_www_port_fragment_and_trailing_slash() -> None:
    norm, domain = normalize_url(
        "HTTPS://WWW.Example.COM:443/blog/post/?utm_source=hn&b=2&ref=abc&a=1#section"
    )
    assert norm == "https://example.com/blog/post?a=1&b=2"
    assert domain == "example.com"

    none_norm, hn_domain = normalize_url(None)
    assert none_norm is None
    assert hn_domain == "news.ycombinator.com"


def test_deduplicate_candidates_keeps_highest_points_and_preserves_ask_hn() -> None:
    c_low = _make_candidate(1, url="https://www.blog.example/a/?utm_medium=rss", points=150)
    c_high = _make_candidate(2, url="https://blog.example/a", points=600)
    ask_1 = _make_candidate(3, url=None, points=300, is_ask_hn=True)
    ask_2 = _make_candidate(4, url=None, points=250, is_ask_hn=True)

    deduped = deduplicate_candidates([c_low, c_high, ask_1, ask_2])
    ids = [c.story_id for c in deduped]
    assert ids == [2, 3, 4]


def test_apply_pilot_cap_enforces_ratio_and_bounds() -> None:
    stories = [
        _make_candidate(i, url=f"https://example.com/{i}", points=500 - i) for i in range(1, 51)
    ]
    asks = [
        _make_candidate(100 + i, url=None, points=400 - i, is_ask_hn=True) for i in range(1, 21)
    ]
    capped = apply_pilot_cap([*stories, *asks], limit=5)
    assert len(capped) == 40
    ask_count = sum(1 for c in capped if c.is_ask_hn)
    assert ask_count == 8


def test_discover_candidates_uses_mock_transport_and_deduplicates(
    mock_algolia_transport: tuple[httpx.MockTransport, list[str]],
) -> None:
    transport, seen_urls = mock_algolia_transport
    with httpx.Client(transport=transport) as client:
        candidates = discover_candidates(
            date(2026, 1, 1), date(2026, 1, 31), limit=5, client=client
        )
    # 5 stories in fixture (1001 & 1002 share normalized URL -> 4 unique) + 1 Ask HN = 5
    ids = {c.story_id for c in candidates}
    assert ids == {1001, 1003, 1004, 1005, 2001}
    assert 1002 not in ids
    assert any("tags=story" in u for u in seen_urls)
    assert any("tags=ask_hn" in u for u in seen_urls)
