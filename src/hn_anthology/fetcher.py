"""Stage 2: Async article extraction (httpx + trafilatura) and Firebase comment fetching."""

from __future__ import annotations

import asyncio
import io
import logging
import random
import re
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from typing import cast
from urllib.parse import urlsplit

import httpx
import trafilatura
from pypdf import PdfReader

from hn_anthology.db import utc_now_iso
from hn_anthology.models import (
    Candidate,
    CommentNode,
    ExtractionStatus,
    FetchedStory,
    count_comment_nodes,
)

logger = logging.getLogger(__name__)

FIREBASE_ITEM_URL = "https://hacker-news.firebaseio.com/v0/item/{item_id}.json"
MAX_RESPONSE_BYTES = 5_000_000
MAX_PDF_BYTES = 10_000_000
MAX_PDF_PAGES = 12
MAX_PDF_CHARS = 20_000
MIN_PDF_WORDS = 200
ARTICLE_SEMAPHORE_LIMIT = 8
FIREBASE_SEMAPHORE_LIMIT = 12

L1_FETCH_LIMIT = 35
L1_KEEP_LIMIT = 18
L2_FETCH_LIMIT = 6
L2_KEEP_LIMIT = 3
L3_FETCH_LIMIT = 4
L3_KEEP_LIMIT = 2
MIN_COMMENT_CHARS = 50

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
PAYWALL_HTTP_STATUSES: frozenset[int] = frozenset({401, 402, 403, 451})

VIDEO_HOSTS: frozenset[str] = frozenset(
    {"youtube.com", "youtu.be", "m.youtube.com", "vimeo.com", "twitch.tv"}
)
SOCIAL_HOSTS: frozenset[str] = frozenset(
    {"x.com", "twitter.com", "reddit.com", "old.reddit.com", "news.ycombinator.com"}
)
CODE_REPO_HOSTS: frozenset[str] = frozenset({"github.com", "gitlab.com"})
TEXT_FILE_EXTENSIONS: tuple[str, ...] = (".md", ".rst", ".txt")

KNOWN_PAYWALL_DOMAINS: frozenset[str] = frozenset(
    {
        "nytimes.com",
        "wsj.com",
        "ft.com",
        "economist.com",
        "bloomberg.com",
        "theatlantic.com",
        "newyorker.com",
        "washingtonpost.com",
        "wired.com",
        "theinformation.com",
        "stratechery.com",
        "barrons.com",
        "businessinsider.com",
    }
)

PAYWALL_MARKERS: tuple[str, ...] = (
    "subscribe to continue",
    "sign in to read",
    "this article is for subscribers",
    "create a free account to read",
    "already a subscriber",
    "verify you are human",
    "enable javascript and cookies",
    "please turn off your ad blocker",
)

USER_AGENT = "Mozilla/5.0 (compatible; HNAnthologyBot/0.1; +https://news.ycombinator.com)"


class _HNHTMLToTextParser(HTMLParser):
    """Minimal HTML-to-text converter tailored to HN's exact comment tag subset."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._in_pre = False
        self._in_code = False
        self._link_href: str | None = None
        self._link_text_parts: list[str] = []

    def _emit(self, text: str) -> None:
        if self._link_href is not None:
            self._link_text_parts.append(text)
        else:
            self._parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l == "p":
            if self._parts:
                self._parts.append("\n\n")
        elif tag_l == "br":
            self._emit("\n")
        elif tag_l == "pre":
            self._in_pre = True
            self._parts.append("\n```\n")
        elif tag_l == "code":
            self._in_code = True
            if not self._in_pre:
                self._emit("`")
        elif tag_l in {"i", "em"}:
            self._emit("*")
        elif tag_l == "a":
            href = dict(attrs).get("href")
            self._link_href = href.strip() if href else None
            self._link_text_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "pre":
            if self._in_pre:
                if not self._parts or not self._parts[-1].endswith("\n"):
                    self._parts.append("\n")
                self._parts.append("```\n")
            self._in_pre = False
        elif tag_l == "code":
            if self._in_code and not self._in_pre:
                self._emit("`")
            self._in_code = False
        elif tag_l in {"i", "em"}:
            self._emit("*")
        elif tag_l == "a":
            self._flush_link()

    def _flush_link(self) -> None:
        label = "".join(self._link_text_parts).strip()
        href = self._link_href
        self._link_href = None
        self._link_text_parts = []
        if href:
            if not label or label == href or _is_truncated_url_label(label, href):
                self._parts.append(href)
            else:
                self._parts.append(f"{label} ({href})")
        elif label:
            self._parts.append(label)

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def get_text(self) -> str:
        if self._link_href is not None or self._link_text_parts:
            self._flush_link()
        raw = "".join(self._parts)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def _is_truncated_url_label(label: str, href: str) -> bool:
    for suffix in ("...", "…"):
        if label.endswith(suffix):
            prefix = label[: -len(suffix)]
            if prefix and href.startswith(prefix):
                return True
    return False


def hn_html_to_text(raw_html: str) -> str:
    """Convert Hacker News comment/story HTML into clean plain text."""
    if not raw_html:
        return ""
    parser = _HNHTMLToTextParser()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def _normalized_host(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if ":" in host:
        host = host.split(":", 1)[0]
    return host


def classify_url(url: str) -> tuple[ExtractionStatus, str] | None:
    """Pre-flight URL classification before issuing an HTTP GET."""
    parts = urlsplit(url)
    host = _normalized_host(url)
    path_l = parts.path.lower()

    if path_l.endswith(".pdf") or (host == "arxiv.org" and path_l.startswith("/pdf/")):
        return "fallback_pdf", "PDF document"
    if host in VIDEO_HOSTS:
        return "fallback_video", "Video link"
    if host in SOCIAL_HOSTS:
        return "fallback_non_article", "Social/discussion link"
    if host in CODE_REPO_HOSTS and not path_l.endswith(TEXT_FILE_EXTENSIONS):
        return "fallback_non_article", "Code repository page"
    return None


def _extract_article_text(html_content: str, url: str) -> str | None:
    extracted = trafilatura.extract(
        html_content,
        url=url,
        include_comments=False,
        include_tables=True,
        favor_precision=True,
        output_format="txt",
    )
    return str(extracted).strip() if extracted else None


def _extract_pdf_text(raw_bytes: bytes) -> str | None:
    """Extract text from the first MAX_PDF_PAGES of a PDF, capped at MAX_PDF_CHARS."""
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
    except Exception:
        return None
    parts: list[str] = []
    total_chars = 0
    for page in reader.pages[:MAX_PDF_PAGES]:
        try:
            page_text = (page.extract_text() or "").strip()
        except Exception:
            continue
        if not page_text:
            continue
        remaining = MAX_PDF_CHARS - total_chars
        if remaining <= 0:
            break
        parts.append(page_text[:remaining])
        total_chars += len(parts[-1])
    joined = "\n\n".join(parts).strip()
    return joined or None


async def fetch_article_content(
    candidate: Candidate,
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> tuple[ExtractionStatus, str | None, int | None, str | None, str | None, int]:
    """Fetch and extract article or PDF text with status, note, HTTP code, URL, text, words."""
    if not candidate.url:
        cleaned = hn_html_to_text(candidate.story_text or "")
        word_count = len(cleaned.split()) if cleaned else 0
        status: ExtractionStatus = "ask_hn" if candidate.is_ask_hn else "self_post"
        return status, None, None, None, cleaned or None, word_count

    preflight = classify_url(candidate.url)
    is_pdf_hint = preflight is not None and preflight[0] == "fallback_pdf"
    if preflight is not None and not is_pdf_hint:
        status, note = preflight
        return status, note, None, candidate.url, None, 0

    is_pdf_response = is_pdf_hint
    async with semaphore:
        try:
            async with client.stream("GET", candidate.url) as resp:
                http_status = resp.status_code
                final_url = str(resp.url)

                if http_status in PAYWALL_HTTP_STATUSES:
                    return (
                        "fallback_paywall",
                        f"HTTP {http_status}",
                        http_status,
                        final_url,
                        None,
                        0,
                    )
                if http_status != 200:
                    return (
                        "fallback_pdf" if is_pdf_hint else "fallback_http_error",
                        f"HTTP {http_status}",
                        http_status,
                        final_url,
                        None,
                        0,
                    )

                content_type_raw = resp.headers.get("content-type", "")
                content_type = content_type_raw.split(";", 1)[0].strip().lower()
                is_pdf_response = is_pdf_hint or content_type == "application/pdf"
                size_limit = MAX_PDF_BYTES if is_pdf_response else MAX_RESPONSE_BYTES

                content_length = resp.headers.get("content-length")
                if (
                    content_length
                    and content_length.isdigit()
                    and (int(content_length) > size_limit)
                ):
                    return (
                        "fallback_pdf" if is_pdf_response else "fallback_non_article",
                        f"Response exceeded {size_limit // 1_000_000} MB limit",
                        http_status,
                        final_url,
                        None,
                        0,
                    )

                if (
                    not is_pdf_response
                    and content_type
                    and not (
                        content_type.startswith("text/html")
                        or content_type.startswith("application/xhtml+xml")
                    )
                ):
                    return (
                        "fallback_non_article",
                        f"Non-HTML content-type: {content_type}",
                        http_status,
                        final_url,
                        None,
                        0,
                    )

                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in resp.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > size_limit:
                        return (
                            "fallback_pdf" if is_pdf_response else "fallback_non_article",
                            f"Response exceeded {size_limit // 1_000_000} MB limit",
                            http_status,
                            final_url,
                            None,
                            0,
                        )
                    chunks.append(chunk)

                encoding = resp.encoding or "utf-8"
                raw_bytes = b"".join(chunks)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return (
                "fallback_pdf" if is_pdf_hint else "fallback_http_error",
                f"Request failed: {type(exc).__name__}",
                None,
                candidate.url,
                None,
                0,
            )

    if is_pdf_response:
        pdf_text = await asyncio.to_thread(_extract_pdf_text, raw_bytes)
        if not pdf_text:
            return (
                "fallback_pdf",
                "PDF text extraction returned empty",
                http_status,
                final_url,
                None,
                0,
            )
        pdf_words = len(pdf_text.split())
        if pdf_words < MIN_PDF_WORDS:
            return (
                "fallback_pdf",
                f"PDF text too short ({pdf_words} words)",
                http_status,
                final_url,
                None,
                pdf_words,
            )
        return "ok", "Extracted from PDF", http_status, final_url, pdf_text, pdf_words

    try:
        html_content = raw_bytes.decode(encoding, errors="replace")
    except LookupError:
        html_content = raw_bytes.decode("utf-8", errors="replace")

    extracted = await asyncio.to_thread(_extract_article_text, html_content, final_url)
    if not extracted:
        return (
            "fallback_extraction_failed",
            "Trafilatura returned empty content",
            http_status,
            final_url,
            None,
            0,
        )

    word_count = len(extracted.split())
    lower_text = extracted.lower()
    lower_html = html_content.lower()
    final_host = _normalized_host(final_url)

    has_paywall_marker = any(
        marker in lower_text or marker in lower_html for marker in PAYWALL_MARKERS
    )
    if (word_count < 400 and has_paywall_marker) or (
        final_host in KNOWN_PAYWALL_DOMAINS and word_count < 350
    ):
        return (
            "fallback_paywall",
            "Paywall or anti-bot gate detected",
            http_status,
            final_url,
            None,
            0,
        )

    if word_count < 200:
        return (
            "fallback_extraction_failed",
            f"Extracted text too short ({word_count} words < 200)",
            http_status,
            final_url,
            None,
            0,
        )

    return "ok", None, http_status, final_url, extracted, word_count


async def _fetch_firebase_item(
    item_id: int,
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    *,
    max_attempts: int = 4,
) -> dict[str, object] | None:
    url = FIREBASE_ITEM_URL.format(item_id=item_id)
    async with semaphore:
        for attempt in range(max_attempts):
            try:
                resp = await client.get(url)
                if resp.status_code in RETRYABLE_STATUS_CODES:
                    raise httpx.HTTPStatusError(
                        f"Firebase HTTP {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError:
                    return None
                return cast(dict[str, object], data) if isinstance(data, dict) else None
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and (
                    exc.response.status_code not in RETRYABLE_STATUS_CODES
                ):
                    return None
                if attempt + 1 >= max_attempts:
                    logger.warning("Firebase item %d failed after retries: %s", item_id, exc)
                    return None
                delay = min(16.0, (2.0**attempt) + random.uniform(0.1, 0.5))
                await asyncio.sleep(delay)
    return None


def _parse_valid_comment(item: dict[str, object] | None, depth: int) -> CommentNode | None:
    if item is None:
        return None
    if item.get("deleted") is True or item.get("dead") is True:
        return None
    if item.get("type") != "comment":
        return None

    by_raw = item.get("by")
    text_raw = item.get("text")
    id_raw = item.get("id")
    if not isinstance(by_raw, str) or not by_raw.strip():
        return None
    if not isinstance(text_raw, str) or not text_raw.strip():
        return None
    if not isinstance(id_raw, int):
        return None

    cleaned = hn_html_to_text(text_raw)
    lowered = cleaned.lower()
    if "[dead]" in lowered or "[flagged]" in lowered:
        return None
    if len(cleaned.strip()) < MIN_COMMENT_CHARS:
        return None

    return CommentNode(
        id=id_raw,
        by=by_raw.strip(),
        text=cleaned,
        time=int(cast(int, item.get("time") or 0)),
        depth=depth,
        children=[],
    )


def _extract_kids(item: dict[str, object] | None, limit: int) -> list[int]:
    if item is None:
        return []
    raw_kids = item.get("kids")
    if not isinstance(raw_kids, list):
        return []
    return [int(kid) for kid in raw_kids[:limit] if isinstance(kid, int)]


async def fetch_comment_tree(
    story_id: int,
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> tuple[list[CommentNode], str | None]:
    """Fetch and prune the official Firebase comment tree preserving kids[] order."""
    root = await _fetch_firebase_item(story_id, client, semaphore)
    if root is None:
        return [], None

    root_text_raw = root.get("text")
    root_text = (
        hn_html_to_text(root_text_raw)
        if isinstance(root_text_raw, str) and root_text_raw.strip()
        else None
    )

    l1_ids = _extract_kids(root, L1_FETCH_LIMIT)
    if not l1_ids:
        return [], root_text

    l1_raw_items = await asyncio.gather(
        *(_fetch_firebase_item(cid, client, semaphore) for cid in l1_ids)
    )
    l1_kept: list[tuple[CommentNode, list[int]]] = []
    for raw_item in l1_raw_items:
        node = _parse_valid_comment(raw_item, depth=1)
        if node is not None:
            l1_kept.append((node, _extract_kids(raw_item, L2_FETCH_LIMIT)))
            if len(l1_kept) >= L1_KEEP_LIMIT:
                break

    # Level 2 batch fetch
    l2_all_ids = [cid for _, kids in l1_kept for cid in kids]
    l2_map: dict[int, dict[str, object] | None] = {}
    if l2_all_ids:
        l2_raw_items = await asyncio.gather(
            *(_fetch_firebase_item(cid, client, semaphore) for cid in l2_all_ids)
        )
        l2_map = dict(zip(l2_all_ids, l2_raw_items, strict=True))

    l2_kept: list[tuple[CommentNode, list[int]]] = []
    for l1_node, l2_ids in l1_kept:
        for cid in l2_ids:
            raw_item = l2_map.get(cid)
            child_node = _parse_valid_comment(raw_item, depth=2)
            if child_node is not None:
                l1_node.children.append(child_node)
                l2_kept.append((child_node, _extract_kids(raw_item, L3_FETCH_LIMIT)))
                if len(l1_node.children) >= L2_KEEP_LIMIT:
                    break

    # Level 3 batch fetch
    l3_all_ids = [cid for _, kids in l2_kept for cid in kids]
    l3_map: dict[int, dict[str, object] | None] = {}
    if l3_all_ids:
        l3_raw_items = await asyncio.gather(
            *(_fetch_firebase_item(cid, client, semaphore) for cid in l3_all_ids)
        )
        l3_map = dict(zip(l3_all_ids, l3_raw_items, strict=True))

    for l2_node, l3_ids in l2_kept:
        for cid in l3_ids:
            child_node = _parse_valid_comment(l3_map.get(cid), depth=3)
            if child_node is not None:
                l2_node.children.append(child_node)
                if len(l2_node.children) >= L3_KEEP_LIMIT:
                    break

    return [node for node, _ in l1_kept], root_text


async def fetch_story(
    candidate: Candidate,
    article_client: httpx.AsyncClient,
    firebase_client: httpx.AsyncClient,
    article_sem: asyncio.Semaphore,
    firebase_sem: asyncio.Semaphore,
) -> FetchedStory:
    """Fetch both article content and official HN Firebase comment tree for one story."""
    article_task = fetch_article_content(candidate, article_client, article_sem)
    comments_task = fetch_comment_tree(candidate.story_id, firebase_client, firebase_sem)
    (
        (status, note, http_status, final_url, article_text, word_count),
        (comments, root_text),
    ) = await asyncio.gather(article_task, comments_task)

    if status == "ask_hn" and root_text:
        article_text = root_text
        word_count = len(root_text.split())

    return FetchedStory(
        story_id=candidate.story_id,
        extraction_status=status,
        extraction_note=note,
        http_status=http_status,
        final_url=final_url,
        article_text=article_text,
        article_word_count=word_count,
        comments=comments,
        comment_count=count_comment_nodes(comments),
        fetched_at=utc_now_iso(),
    )


async def fetch_stories(
    candidates: Sequence[Candidate],
    *,
    article_client: httpx.AsyncClient | None = None,
    firebase_client: httpx.AsyncClient | None = None,
    on_fetched: Callable[[FetchedStory], None] | None = None,
) -> list[FetchedStory]:
    """Fetch multiple stories concurrently, invoking on_fetched as each completes."""
    if not candidates:
        return []

    owns_article = article_client is None
    owns_firebase = firebase_client is None
    art_client = article_client or httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(20.0),
        headers={"User-Agent": USER_AGENT},
    )
    fb_client = firebase_client or httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        headers={"User-Agent": USER_AGENT},
    )
    article_sem = asyncio.Semaphore(ARTICLE_SEMAPHORE_LIMIT)
    firebase_sem = asyncio.Semaphore(FIREBASE_SEMAPHORE_LIMIT)

    results: list[FetchedStory] = []
    tasks: list[asyncio.Task[FetchedStory]] = []
    try:
        tasks = [
            asyncio.create_task(fetch_story(cand, art_client, fb_client, article_sem, firebase_sem))
            for cand in candidates
        ]
        for task in asyncio.as_completed(tasks):
            fetched = await task
            if on_fetched is not None:
                on_fetched(fetched)
            results.append(fetched)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if owns_article:
            await art_client.aclose()
        if owns_firebase:
            await fb_client.aclose()

    return results
