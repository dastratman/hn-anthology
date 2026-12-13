"""Offline tests for Stage 2 article extraction, HTML-to-text, and Firebase comment tree."""

from __future__ import annotations

import asyncio

import httpx

from hn_anthology.algolia import normalize_url
from hn_anthology.fetcher import (
    classify_url,
    fetch_article_content,
    fetch_comment_tree,
    hn_html_to_text,
)
from hn_anthology.models import Candidate


def _cand(story_id: int, url: str | None, *, is_ask_hn: bool = False) -> Candidate:
    norm, domain = normalize_url(url)
    return Candidate(
        story_id=story_id,
        title=f"Title {story_id}",
        url=url,
        normalized_url=norm,
        domain=domain,
        author="user",
        points=500,
        num_comments=100,
        created_at_i=1768435200,
        created_at_iso="2026-01-15T00:00:00Z",
        is_ask_hn=is_ask_hn,
        story_text="Fallback Ask HN text",
        window_key="2026-01-01_2026-01-31",
        discovered_at="2026-01-31T00:00:00+00:00",
    )


def test_hn_html_to_text_converts_hn_markup_and_untruncates_links() -> None:
    raw = (
        "First paragraph with <i>italics</i> and <code>inline()</code>."
        "<p><pre><code>x = 1\ny = 2</code></pre>"
        '<p>Check <a href="https://example.com/long/path/doc">https://example.com/lon...</a> '
        'and <a href="https://example.com/other">docs</a> &amp; &quot;quotes&quot;.'
    )
    text = hn_html_to_text(raw)
    assert "*italics*" in text
    assert "`inline()`" in text
    assert "```\nx = 1\ny = 2\n```" in text
    assert "https://example.com/long/path/doc" in text
    assert "docs (https://example.com/other)" in text
    assert '& "quotes"' in text


def test_hn_html_to_text_does_not_double_unescape_entities() -> None:
    raw = "Escape HTML as &amp;lt;script&amp;gt; and &amp;amp; in templates."
    text = hn_html_to_text(raw)
    assert text == "Escape HTML as &lt;script&gt; and &amp; in templates."


async def test_fetch_article_content_handles_redirect_loop_and_bogus_charset() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "loop.example" in str(request.url):
            raise httpx.TooManyRedirects("Redirect loop")
        return httpx.Response(
            200,
            content=("<html><body><article>" + ("word " * 250) + "</article></body></html>").encode(
                "utf-8"
            ),
            headers={"Content-Type": "text/html; charset=bogus-charset-999"},
        )

    sem = asyncio.Semaphore(2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status_loop, note_loop, _, _, _, _ = await fetch_article_content(
            _cand(2001, "https://loop.example/a"), client, sem
        )
        assert status_loop == "fallback_http_error"
        assert note_loop is not None and "TooManyRedirects" in note_loop

        status_charset, _, http_code, _, text_ok, words_ok = await fetch_article_content(
            _cand(2002, "https://charset.example/a"), client, sem
        )
        assert status_charset == "ok"
        assert http_code == 200
        assert text_ok is not None and words_ok >= 200


def test_classify_url_detects_pdf_video_social_and_repo() -> None:
    assert classify_url("https://arxiv.org/pdf/2601.12345.pdf") == (
        "fallback_pdf",
        "PDF document",
    )
    assert classify_url("https://www.youtube.com/watch?v=abc") == (
        "fallback_video",
        "Video link",
    )
    assert classify_url("https://x.com/user/status/123") == (
        "fallback_non_article",
        "Social/discussion link",
    )
    assert classify_url("https://github.com/org/repo") == (
        "fallback_non_article",
        "Code repository page",
    )
    assert classify_url("https://github.com/org/repo/blob/main/README.md") is None
    assert classify_url("https://systemsblog.example/sqlite-scales") is None


async def test_fetch_article_content_good_paywall_and_http_errors(
    mock_article_transport: tuple[httpx.MockTransport, list[str]],
) -> None:
    transport, _ = mock_article_transport
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        status_ok, _, http_ok, _, text_ok, words_ok = await fetch_article_content(
            _cand(1001, "https://systemsblog.example/sqlite-scales"), client, sem
        )
        assert status_ok == "ok"
        assert http_ok == 200
        assert text_ok is not None
        assert words_ok >= 200

        status_pw, _, _, _, text_pw, _ = await fetch_article_content(
            _cand(1003, "https://paywalled.example/microservices-cost"), client, sem
        )
        assert status_pw == "fallback_paywall"
        assert text_pw is None

        status_403, note_403, http_403, _, _, _ = await fetch_article_content(
            _cand(1006, "https://forbidden.example/post"), client, sem
        )
        assert status_403 == "fallback_paywall"
        assert http_403 == 403
        assert note_403 == "HTTP 403"

        status_404, note_404, http_404, _, _, _ = await fetch_article_content(
            _cand(1007, "https://missing.example/post"), client, sem
        )
        assert status_404 == "fallback_http_error"
        assert http_404 == 404
        assert note_404 == "HTTP 404"


async def test_fetch_comment_tree_preserves_kids_order_prunes_and_caps_depth(
    mock_firebase_transport: tuple[httpx.MockTransport, list[str]],
) -> None:
    transport, _ = mock_firebase_transport
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(transport=transport) as client:
        roots, _ = await fetch_comment_tree(1001, client, sem)

    # kids=[1101, 1102(dead), 1103(<50 chars), 1104, 1105([flagged])] -> [1101, 1104] in order
    assert [r.id for r in roots] == [1101, 1104]
    assert roots[0].by == "AliceDev"
    assert roots[0].depth == 1
    assert "https://litestream.io/guides/production/overview" in roots[0].text

    # 1101 kids=[1201, 1202(deleted)] -> [1201]
    assert [c.id for c in roots[0].children] == [1201]
    assert roots[0].children[0].depth == 2

    # 1201 kids=[1301] -> depth 3 kept; 1301 kids=[1401] -> depth 4 NOT fetched/included
    assert [c.id for c in roots[0].children[0].children] == [1301]
    assert roots[0].children[0].children[0].depth == 3
    assert roots[0].children[0].children[0].children == []


async def test_fetch_article_content_self_post_vs_ask_hn_and_pdf_fallback() -> None:
    sem = asyncio.Semaphore(2)
    show_hn = Candidate(
        story_id=501,
        title="Show HN: DIY controller",
        url=None,
        normalized_url=None,
        domain="news.ycombinator.com",
        author="maker",
        points=400,
        num_comments=90,
        created_at_i=1_760_000_000,
        created_at_iso="2026-01-10T00:00:00Z",
        is_ask_hn=False,
        story_text="Built a controller out of ESP32 boards.",
        window_key="w",
        discovered_at="2026-01-10T00:00:00Z",
    )
    pdf_cand = Candidate(
        story_id=502,
        title="Paper [pdf]",
        url="https://example.org/paper.pdf",
        normalized_url="https://example.org/paper.pdf",
        domain="example.org",
        author="researcher",
        points=300,
        num_comments=80,
        created_at_i=1_760_000_000,
        created_at_iso="2026-01-10T00:00:00Z",
        is_ask_hn=False,
        story_text=None,
        window_key="w",
        discovered_at="2026-01-10T00:00:00Z",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/paper.pdf"
        return httpx.Response(
            200,
            headers={"content-type": "application/pdf"},
            content=b"not a valid pdf binary",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status_self, _, _, _, text_self, _ = await fetch_article_content(show_hn, client, sem)
        status_pdf, note_pdf, http_pdf, _, _, _ = await fetch_article_content(pdf_cand, client, sem)

    assert status_self == "self_post"
    assert text_self == "Built a controller out of ESP32 boards."
    assert status_pdf == "fallback_pdf"
    assert http_pdf == 200
    assert note_pdf == "PDF text extraction returned empty"
