"""Stage 1A: Monthly-sliced HN Algolia discovery, URL normalization, and deduplication."""

from __future__ import annotations

import calendar
import logging
import random
import time
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from typing import cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from hn_anthology.db import utc_now_iso
from hn_anthology.models import Candidate

logger = logging.getLogger(__name__)

ALGOLIA_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
MIN_COMMENTS = 40
STORIES_PER_MONTH = 120
ASK_HN_PER_MONTH = 25
STORY_MAX_PAGES = 3
HITS_PER_PAGE = 100

TRACKING_QUERY_PARAMS: frozenset[str] = frozenset(
    {"ref", "fbclid", "gclid", "mc_cid", "mc_eid", "s", "si", "source", "share"}
)
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


def slice_date_range_by_month(
    start_date: date,
    end_date: date,
    *,
    pilot_mode: bool = False,
) -> list[tuple[int, int]]:
    """Split [start_date, end_date] into UTC calendar-month (start_ts, end_ts) slices."""
    if start_date > end_date:
        raise ValueError(f"start_date ({start_date}) must be <= end_date ({end_date})")

    slices: list[tuple[int, int]] = []
    cur_year, cur_month = start_date.year, start_date.month

    while (cur_year, cur_month) <= (end_date.year, end_date.month):
        month_start_day = (
            start_date.day if (cur_year, cur_month) == (start_date.year, start_date.month) else 1
        )
        last_day_of_month = calendar.monthrange(cur_year, cur_month)[1]
        month_end_day = (
            end_date.day
            if (cur_year, cur_month) == (end_date.year, end_date.month)
            else last_day_of_month
        )

        start_dt = datetime(cur_year, cur_month, month_start_day, 0, 0, 0, tzinfo=UTC)
        end_dt = datetime(cur_year, cur_month, month_end_day, 23, 59, 59, tzinfo=UTC)
        slices.append((int(start_dt.timestamp()), int(end_dt.timestamp())))

        if cur_month == 12:
            cur_year += 1
            cur_month = 1
        else:
            cur_month += 1

    if pilot_mode and len(slices) > 2:
        return slices[-2:]
    return slices


def normalize_url(url: str | None) -> tuple[str | None, str]:
    """Normalize a story URL and return (normalized_url, display_domain)."""
    if not url or not url.strip():
        return None, "news.ycombinator.com"

    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]

    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
    ]
    filtered_params.sort(key=lambda kv: (kv[0], kv[1]))
    query = urlencode(filtered_params, doseq=True)

    path = parts.path
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    if not path:
        path = "/"

    normalized = urlunsplit((scheme, netloc, path, query, ""))
    domain = netloc or "news.ycombinator.com"
    return normalized, domain


def _hit_to_candidate(
    hit: dict[str, object],
    window_key: str,
    discovered_at: str,
    *,
    force_ask_hn: bool = False,
) -> Candidate | None:
    object_id = hit.get("objectID")
    title_raw = hit.get("title")
    if not isinstance(object_id, str) or not object_id.isdigit():
        return None
    if not isinstance(title_raw, str) or not title_raw.strip():
        return None

    story_id = int(object_id)
    title = title_raw.strip()
    url_raw = hit.get("url")
    url = url_raw.strip() if isinstance(url_raw, str) and url_raw.strip() else None

    tags_raw = hit.get("_tags", [])
    tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
    is_ask_hn = (
        force_ask_hn or "ask_hn" in tags or (url is None and title.lower().startswith("ask hn:"))
    )

    normalized_url, domain = normalize_url(url)
    author = str(hit.get("author") or "unknown")
    points = int(cast(int, hit.get("points") or 0))
    num_comments = int(cast(int, hit.get("num_comments") or 0))
    created_at_i = int(cast(int, hit.get("created_at_i") or 0))
    created_at_iso = str(
        hit.get("created_at") or datetime.fromtimestamp(created_at_i, tz=UTC).isoformat()
    )
    story_text_raw = hit.get("story_text")
    story_text = (
        story_text_raw.strip()
        if isinstance(story_text_raw, str) and story_text_raw.strip()
        else None
    )

    return Candidate(
        story_id=story_id,
        title=title,
        url=url,
        normalized_url=normalized_url,
        domain=domain,
        author=author,
        points=points,
        num_comments=num_comments,
        created_at_i=created_at_i,
        created_at_iso=created_at_iso,
        is_ask_hn=is_ask_hn,
        story_text=story_text,
        window_key=window_key,
        discovered_at=discovered_at,
    )


def _rank_key(candidate: Candidate) -> tuple[int, int, int]:
    return (-candidate.points, -candidate.num_comments, candidate.story_id)


def deduplicate_candidates(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Deduplicate by story_id and normalized_url, keeping the highest-points story."""
    by_id: dict[int, Candidate] = {}
    for cand in candidates:
        existing = by_id.get(cand.story_id)
        if existing is None or _rank_key(cand) < _rank_key(existing):
            by_id[cand.story_id] = cand

    by_url: dict[str, Candidate] = {}
    self_posts: list[Candidate] = []
    for cand in by_id.values():
        if cand.normalized_url is None:
            self_posts.append(cand)
            continue
        existing = by_url.get(cand.normalized_url)
        if existing is None or _rank_key(cand) < _rank_key(existing):
            by_url[cand.normalized_url] = cand

    deduped = [*by_url.values(), *self_posts]
    deduped.sort(key=_rank_key)
    return deduped


def apply_pilot_cap(candidates: Sequence[Candidate], limit: int) -> list[Candidate]:
    """Cap pilot candidates to 30-50 items with ~80% stories and ~20% Ask HN."""
    pilot_cap = min(max(limit * 8, 30), 50)
    if len(candidates) <= pilot_cap:
        return sorted(candidates, key=_rank_key)

    stories = sorted((c for c in candidates if not c.is_ask_hn), key=_rank_key)
    ask_hns = sorted((c for c in candidates if c.is_ask_hn), key=_rank_key)

    story_quota = round(pilot_cap * 0.8)
    ask_quota = pilot_cap - story_quota

    chosen_stories = stories[:story_quota]
    chosen_asks = ask_hns[:ask_quota]

    remaining_slots = pilot_cap - (len(chosen_stories) + len(chosen_asks))
    if remaining_slots > 0:
        leftover = sorted([*stories[story_quota:], *ask_hns[ask_quota:]], key=_rank_key)
        chosen = [*chosen_stories, *chosen_asks, *leftover[:remaining_slots]]
    else:
        chosen = [*chosen_stories, *chosen_asks]

    chosen.sort(key=_rank_key)
    return chosen


def _get_json_with_retry(
    client: httpx.Client,
    params: dict[str, str | int],
    *,
    max_attempts: int = 4,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, object]:
    sleeper = sleep_fn or time.sleep
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            resp = client.get(ALGOLIA_SEARCH_URL, params=params)
            if resp.status_code in RETRYABLE_STATUS_CODES:
                raise httpx.HTTPStatusError(
                    f"Algolia HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("Unexpected non-object JSON from Algolia")
            return cast(dict[str, object], data)
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_exc = exc
            if isinstance(exc, httpx.HTTPStatusError) and (
                exc.response.status_code not in RETRYABLE_STATUS_CODES
            ):
                raise
            if attempt + 1 >= max_attempts:
                break
            delay = min(16.0, (2.0**attempt) + random.uniform(0.1, 0.5))
            logger.warning(
                "Algolia request failed (%s); retrying in %.1fs (%d/%d)",
                exc,
                delay,
                attempt + 1,
                max_attempts - 1,
            )
            sleeper(delay)
    assert last_exc is not None
    raise last_exc


def _query_algolia_slice(
    client: httpx.Client,
    *,
    tag: str,
    m_start: int,
    m_end: int,
    max_pages: int,
    keep_top: int,
    window_key: str,
    discovered_at: str,
) -> list[Candidate]:
    numeric_filters = f"created_at_i>={m_start},created_at_i<={m_end},num_comments>={MIN_COMMENTS}"
    slice_candidates: list[Candidate] = []
    for page in range(max_pages):
        data = _get_json_with_retry(
            client,
            {
                "tags": tag,
                "numericFilters": numeric_filters,
                "hitsPerPage": HITS_PER_PAGE,
                "page": page,
            },
        )
        raw_hits = data.get("hits", [])
        if not isinstance(raw_hits, list) or not raw_hits:
            break
        for raw_hit in raw_hits:
            if isinstance(raw_hit, dict):
                cand = _hit_to_candidate(
                    cast(dict[str, object], raw_hit),
                    window_key=window_key,
                    discovered_at=discovered_at,
                    force_ask_hn=(tag == "ask_hn"),
                )
                if cand is not None:
                    slice_candidates.append(cand)
        nb_pages = int(cast(int, data.get("nbPages") or 0))
        if page + 1 >= nb_pages:
            break

    slice_candidates.sort(key=_rank_key)
    return slice_candidates[:keep_top]


def discover_candidates(
    start_date: date,
    end_date: date,
    *,
    limit: int,
    client: httpx.Client | None = None,
) -> list[Candidate]:
    """Discover, normalize, and deduplicate HN stories and Ask HN threads via Algolia."""
    pilot_mode = limit <= 10
    window_key = f"{start_date.isoformat()}_{end_date.isoformat()}"
    discovered_at = utc_now_iso()
    slices = slice_date_range_by_month(start_date, end_date, pilot_mode=pilot_mode)

    owns_client = client is None
    http_client = client or httpx.Client(
        timeout=httpx.Timeout(20.0),
        headers={"User-Agent": "HNAnthologyBot/0.1 (+https://news.ycombinator.com)"},
    )
    try:
        all_candidates: list[Candidate] = []
        for m_start, m_end in slices:
            stories = _query_algolia_slice(
                http_client,
                tag="story",
                m_start=m_start,
                m_end=m_end,
                max_pages=STORY_MAX_PAGES,
                keep_top=STORIES_PER_MONTH,
                window_key=window_key,
                discovered_at=discovered_at,
            )
            ask_hns = _query_algolia_slice(
                http_client,
                tag="ask_hn",
                m_start=m_start,
                m_end=m_end,
                max_pages=1,
                keep_top=ASK_HN_PER_MONTH,
                window_key=window_key,
                discovered_at=discovered_at,
            )
            all_candidates.extend(stories)
            all_candidates.extend(ask_hns)
    finally:
        if owns_client:
            http_client.close()

    deduped = deduplicate_candidates(all_candidates)
    if pilot_mode:
        deduped = apply_pilot_cap(deduped, limit)
    logger.info(
        "Stage 1A discovered %d deduplicated candidates (%d monthly slices, pilot=%s)",
        len(deduped),
        len(slices),
        pilot_mode,
    )
    return deduped
