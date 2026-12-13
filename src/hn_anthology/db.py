"""SQLite persistence and resumable stage caching for hn-anthology."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import cast

from hn_anthology.models import (
    Candidate,
    ChapterSpec,
    CommentNode,
    ExclusionReason,
    ExtractionStatus,
    FetchedStory,
    FilteredCandidate,
    SelectedFinalist,
    SummarizedStory,
    SynthesizedEntry,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    start_date      TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    target_limit    INTEGER NOT NULL,
    pilot_mode      INTEGER NOT NULL,
    output_path     TEXT NOT NULL,
    total_cost_usd  REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS candidates (
    story_id        INTEGER PRIMARY KEY,
    title           TEXT NOT NULL,
    url             TEXT,
    normalized_url  TEXT,
    domain          TEXT NOT NULL,
    author          TEXT NOT NULL,
    points          INTEGER NOT NULL,
    num_comments    INTEGER NOT NULL,
    created_at_i    INTEGER NOT NULL,
    created_at_iso  TEXT NOT NULL,
    is_ask_hn       INTEGER NOT NULL DEFAULT 0,
    story_text      TEXT,
    window_key      TEXT NOT NULL,
    discovered_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_candidates_window
    ON candidates(window_key, points DESC);

CREATE TABLE IF NOT EXISTS filtered (
    story_id              INTEGER PRIMARY KEY REFERENCES candidates(story_id),
    timelessness_score    INTEGER NOT NULL,
    insight_density_score INTEGER NOT NULL,
    composite_score       REAL NOT NULL,
    excluded              INTEGER NOT NULL,
    exclusion_reason      TEXT NOT NULL,
    topic_tag             TEXT NOT NULL,
    rationale             TEXT NOT NULL,
    dedupe_group          TEXT,
    selected              INTEGER NOT NULL DEFAULT 0,
    final_rank            INTEGER,
    model_name            TEXT NOT NULL,
    scored_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_filtered_selected
    ON filtered(selected, final_rank);

CREATE TABLE IF NOT EXISTS fetched (
    story_id            INTEGER PRIMARY KEY REFERENCES candidates(story_id),
    extraction_status   TEXT NOT NULL,
    extraction_note     TEXT,
    http_status         INTEGER,
    final_url           TEXT,
    article_text        TEXT,
    article_word_count  INTEGER NOT NULL DEFAULT 0,
    comments_json       TEXT NOT NULL,
    comment_count       INTEGER NOT NULL DEFAULT 0,
    fetched_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS summarized (
    story_id              INTEGER PRIMARY KEY REFERENCES candidates(story_id),
    read_original_verdict TEXT NOT NULL,
    read_original_reason  TEXT NOT NULL,
    entry_json            TEXT NOT NULL,
    model_name            TEXT NOT NULL,
    prompt_version        TEXT NOT NULL,
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cost_usd              REAL NOT NULL DEFAULT 0.0,
    summarized_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chapters (
    cluster_key     TEXT NOT NULL,
    chapter_number  INTEGER NOT NULL,
    title           TEXT NOT NULL,
    subtitle        TEXT NOT NULL,
    model_name      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (cluster_key, chapter_number)
);

CREATE TABLE IF NOT EXISTS chapter_entries (
    cluster_key     TEXT NOT NULL,
    chapter_number  INTEGER NOT NULL,
    story_id        INTEGER NOT NULL REFERENCES candidates(story_id),
    position        INTEGER NOT NULL,
    PRIMARY KEY (cluster_key, story_id),
    FOREIGN KEY (cluster_key, chapter_number)
        REFERENCES chapters(cluster_key, chapter_number)
);

CREATE TABLE IF NOT EXISTS discovery_cache (
    window_key      TEXT PRIMARY KEY,
    is_full         INTEGER NOT NULL,
    discovered_at   TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def compute_cluster_key(story_ids: Sequence[int], target_chapters: int) -> str:
    """Compute a deterministic SHA-256 cache key for thematic clustering."""
    canonical = ",".join(str(sid) for sid in sorted(story_ids)) + f":{target_chapters}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_to_candidate(row: sqlite3.Row) -> Candidate:
    return Candidate(
        story_id=int(row["story_id"]),
        title=str(row["title"]),
        url=cast(str | None, row["url"]),
        normalized_url=cast(str | None, row["normalized_url"]),
        domain=str(row["domain"]),
        author=str(row["author"]),
        points=int(row["points"]),
        num_comments=int(row["num_comments"]),
        created_at_i=int(row["created_at_i"]),
        created_at_iso=str(row["created_at_iso"]),
        is_ask_hn=bool(row["is_ask_hn"]),
        story_text=cast(str | None, row["story_text"]),
        window_key=str(row["window_key"]),
        discovered_at=str(row["discovered_at"]),
    )


def _row_to_filtered(row: sqlite3.Row) -> FilteredCandidate:
    return FilteredCandidate(
        story_id=int(row["story_id"]),
        timelessness_score=int(row["timelessness_score"]),
        insight_density_score=int(row["insight_density_score"]),
        composite_score=float(row["composite_score"]),
        excluded=bool(row["excluded"]),
        exclusion_reason=cast(ExclusionReason, str(row["exclusion_reason"])),
        topic_tag=str(row["topic_tag"]),
        rationale=str(row["rationale"]),
        dedupe_group=cast(str | None, row["dedupe_group"]),
        selected=bool(row["selected"]),
        final_rank=cast(int | None, row["final_rank"]),
        model_name=str(row["model_name"]),
        scored_at=str(row["scored_at"]),
    )


def _row_to_fetched(row: sqlite3.Row) -> FetchedStory:
    raw_comments = json.loads(str(row["comments_json"]))
    comments: list[CommentNode] = []
    if isinstance(raw_comments, list):
        for item in raw_comments:
            if isinstance(item, dict):
                comments.append(CommentNode.from_dict(cast(dict[str, object], item)))
    return FetchedStory(
        story_id=int(row["story_id"]),
        extraction_status=cast(ExtractionStatus, str(row["extraction_status"])),
        extraction_note=cast(str | None, row["extraction_note"]),
        http_status=cast(int | None, row["http_status"]),
        final_url=cast(str | None, row["final_url"]),
        article_text=cast(str | None, row["article_text"]),
        article_word_count=int(row["article_word_count"]),
        comments=comments,
        comment_count=int(row["comment_count"]),
        fetched_at=str(row["fetched_at"]),
    )


def _row_to_summarized(row: sqlite3.Row) -> SummarizedStory:
    entry = SynthesizedEntry.model_validate_json(str(row["entry_json"]))
    return SummarizedStory(
        story_id=int(row["story_id"]),
        entry=entry,
        model_name=str(row["model_name"]),
        prompt_version=str(row["prompt_version"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        cost_usd=float(row["cost_usd"]),
        summarized_at=str(row["summarized_at"]),
    )


class AnthologyDB:
    """Typed SQLite repository for all pipeline stages."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> AnthologyDB:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def start_run(
        self,
        start_date: str,
        end_date: str,
        target_limit: int,
        pilot_mode: bool,
        output_path: Path,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO runs (
                started_at, start_date, end_date, target_limit, pilot_mode, output_path
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                start_date,
                end_date,
                target_limit,
                int(pilot_mode),
                str(output_path),
            ),
        )
        self.conn.commit()
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, total_cost_usd: float) -> None:
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, total_cost_usd = ? WHERE run_id = ?",
            (utc_now_iso(), round(total_cost_usd, 6), run_id),
        )
        self.conn.commit()

    def upsert_candidates(self, candidates: Sequence[Candidate]) -> None:
        if not candidates:
            return
        self.conn.executemany(
            """
            INSERT INTO candidates (
                story_id, title, url, normalized_url, domain, author, points,
                num_comments, created_at_i, created_at_iso, is_ask_hn,
                story_text, window_key, discovered_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(story_id) DO UPDATE SET
                title = excluded.title,
                url = excluded.url,
                normalized_url = excluded.normalized_url,
                domain = excluded.domain,
                points = MAX(candidates.points, excluded.points),
                num_comments = MAX(candidates.num_comments, excluded.num_comments),
                story_text = COALESCE(excluded.story_text, candidates.story_text),
                window_key = excluded.window_key
            """,
            [
                (
                    c.story_id,
                    c.title,
                    c.url,
                    c.normalized_url,
                    c.domain,
                    c.author,
                    c.points,
                    c.num_comments,
                    c.created_at_i,
                    c.created_at_iso,
                    int(c.is_ask_hn),
                    c.story_text,
                    c.window_key,
                    c.discovered_at,
                )
                for c in candidates
            ],
        )
        self.conn.commit()

    def get_candidates(self, window_key: str) -> list[Candidate]:
        rows = self.conn.execute(
            "SELECT * FROM candidates WHERE window_key = ? ORDER BY points DESC, story_id ASC",
            (window_key,),
        ).fetchall()
        return [_row_to_candidate(row) for row in rows]

    def record_discovery(self, window_key: str, *, is_full: bool) -> None:
        self.conn.execute(
            """
            INSERT INTO discovery_cache (window_key, is_full, discovered_at)
            VALUES (?, ?, ?)
            ON CONFLICT(window_key) DO UPDATE SET
                is_full = MAX(discovery_cache.is_full, excluded.is_full),
                discovered_at = excluded.discovered_at
            """,
            (window_key, int(is_full), utc_now_iso()),
        )
        self.conn.commit()

    def has_full_discovery(self, window_key: str) -> bool:
        row = self.conn.execute(
            "SELECT is_full FROM discovery_cache WHERE window_key = ?",
            (window_key,),
        ).fetchone()
        return bool(row and int(row["is_full"]) == 1)

    def get_unfiltered_candidates(self, window_key: str) -> list[Candidate]:
        rows = self.conn.execute(
            """
            SELECT c.* FROM candidates c
            LEFT JOIN filtered f ON f.story_id = c.story_id
            WHERE c.window_key = ? AND f.story_id IS NULL
            ORDER BY c.points DESC, c.story_id ASC
            """,
            (window_key,),
        ).fetchall()
        return [_row_to_candidate(row) for row in rows]

    def upsert_filtered(self, records: Sequence[FilteredCandidate]) -> None:
        if not records:
            return
        self.conn.executemany(
            """
            INSERT INTO filtered (
                story_id, timelessness_score, insight_density_score, composite_score,
                excluded, exclusion_reason, topic_tag, rationale, dedupe_group,
                selected, final_rank, model_name, scored_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(story_id) DO UPDATE SET
                timelessness_score = excluded.timelessness_score,
                insight_density_score = excluded.insight_density_score,
                composite_score = excluded.composite_score,
                excluded = excluded.excluded,
                exclusion_reason = excluded.exclusion_reason,
                topic_tag = excluded.topic_tag,
                rationale = excluded.rationale,
                model_name = excluded.model_name,
                scored_at = excluded.scored_at
            """,
            [
                (
                    r.story_id,
                    r.timelessness_score,
                    r.insight_density_score,
                    r.composite_score,
                    int(r.excluded),
                    r.exclusion_reason,
                    r.topic_tag,
                    r.rationale,
                    r.dedupe_group,
                    int(r.selected),
                    r.final_rank,
                    r.model_name,
                    r.scored_at,
                )
                for r in records
            ],
        )
        self.conn.commit()

    def get_filtered_for_window(self, window_key: str) -> list[tuple[Candidate, FilteredCandidate]]:
        rows = self.conn.execute(
            """
            SELECT
                c.story_id, c.title, c.url, c.normalized_url, c.domain, c.author,
                c.points, c.num_comments, c.created_at_i, c.created_at_iso,
                c.is_ask_hn, c.story_text, c.window_key, c.discovered_at,
                f.timelessness_score, f.insight_density_score, f.composite_score,
                f.excluded, f.exclusion_reason, f.topic_tag, f.rationale,
                f.dedupe_group, f.selected, f.final_rank, f.model_name, f.scored_at
            FROM candidates c
            JOIN filtered f ON f.story_id = c.story_id
            WHERE c.window_key = ?
            ORDER BY f.composite_score DESC, c.points DESC, c.story_id ASC
            """,
            (window_key,),
        ).fetchall()
        return [(_row_to_candidate(row), _row_to_filtered(row)) for row in rows]

    def reset_window_selection(self, window_key: str) -> None:
        self.conn.execute(
            """
            UPDATE filtered
            SET selected = 0, final_rank = NULL, dedupe_group = NULL
            WHERE story_id IN (SELECT story_id FROM candidates WHERE window_key = ?)
            """,
            (window_key,),
        )
        self.conn.commit()

    def mark_selected(self, selections: Sequence[SelectedFinalist]) -> None:
        if not selections:
            return
        self.conn.executemany(
            """
            UPDATE filtered
            SET selected = 1, final_rank = ?, dedupe_group = ?
            WHERE story_id = ?
            """,
            [(s.final_rank, s.dedupe_group, s.story_id) for s in selections],
        )
        self.conn.commit()

    def get_selected_stories(self, window_key: str) -> list[tuple[Candidate, FilteredCandidate]]:
        rows = self.conn.execute(
            """
            SELECT
                c.story_id, c.title, c.url, c.normalized_url, c.domain, c.author,
                c.points, c.num_comments, c.created_at_i, c.created_at_iso,
                c.is_ask_hn, c.story_text, c.window_key, c.discovered_at,
                f.timelessness_score, f.insight_density_score, f.composite_score,
                f.excluded, f.exclusion_reason, f.topic_tag, f.rationale,
                f.dedupe_group, f.selected, f.final_rank, f.model_name, f.scored_at
            FROM candidates c
            JOIN filtered f ON f.story_id = c.story_id
            WHERE c.window_key = ? AND f.selected = 1
            ORDER BY f.final_rank ASC, c.story_id ASC
            """,
            (window_key,),
        ).fetchall()
        return [(_row_to_candidate(row), _row_to_filtered(row)) for row in rows]

    def upsert_fetched(self, record: FetchedStory) -> None:
        comments_json = json.dumps([c.to_dict() for c in record.comments], ensure_ascii=False)
        self.conn.execute(
            """
            INSERT INTO fetched (
                story_id, extraction_status, extraction_note, http_status,
                final_url, article_text, article_word_count, comments_json,
                comment_count, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(story_id) DO UPDATE SET
                extraction_status = excluded.extraction_status,
                extraction_note = excluded.extraction_note,
                http_status = excluded.http_status,
                final_url = excluded.final_url,
                article_text = excluded.article_text,
                article_word_count = excluded.article_word_count,
                comments_json = excluded.comments_json,
                comment_count = excluded.comment_count,
                fetched_at = excluded.fetched_at
            """,
            (
                record.story_id,
                record.extraction_status,
                record.extraction_note,
                record.http_status,
                record.final_url,
                record.article_text,
                record.article_word_count,
                comments_json,
                record.comment_count,
                record.fetched_at,
            ),
        )
        self.conn.commit()

    def get_fetched_ids(self, story_ids: Sequence[int]) -> set[int]:
        if not story_ids:
            return set()
        placeholders = ",".join("?" for _ in story_ids)
        rows = self.conn.execute(
            f"SELECT story_id FROM fetched WHERE story_id IN ({placeholders})",
            tuple(story_ids),
        ).fetchall()
        return {int(row["story_id"]) for row in rows}

    def get_fetched_map(self, story_ids: Sequence[int]) -> dict[int, FetchedStory]:
        if not story_ids:
            return {}
        placeholders = ",".join("?" for _ in story_ids)
        rows = self.conn.execute(
            f"SELECT * FROM fetched WHERE story_id IN ({placeholders})",
            tuple(story_ids),
        ).fetchall()
        return {int(row["story_id"]): _row_to_fetched(row) for row in rows}

    def upsert_summarized(self, record: SummarizedStory) -> None:
        self.conn.execute(
            """
            INSERT INTO summarized (
                story_id, read_original_verdict, read_original_reason,
                entry_json, model_name, prompt_version, input_tokens,
                output_tokens, cost_usd, summarized_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(story_id) DO UPDATE SET
                read_original_verdict = excluded.read_original_verdict,
                read_original_reason = excluded.read_original_reason,
                entry_json = excluded.entry_json,
                model_name = excluded.model_name,
                prompt_version = excluded.prompt_version,
                input_tokens = excluded.input_tokens,
                output_tokens = excluded.output_tokens,
                cost_usd = excluded.cost_usd,
                summarized_at = excluded.summarized_at
            """,
            (
                record.story_id,
                record.entry.read_original_verdict,
                record.entry.read_original_reason,
                record.entry.model_dump_json(),
                record.model_name,
                record.prompt_version,
                record.input_tokens,
                record.output_tokens,
                record.cost_usd,
                record.summarized_at,
            ),
        )
        self.conn.commit()

    def get_summarized_ids(self, story_ids: Sequence[int]) -> set[int]:
        if not story_ids:
            return set()
        placeholders = ",".join("?" for _ in story_ids)
        rows = self.conn.execute(
            f"SELECT story_id FROM summarized WHERE story_id IN ({placeholders})",
            tuple(story_ids),
        ).fetchall()
        return {int(row["story_id"]) for row in rows}

    def get_summarized_map(self, story_ids: Sequence[int]) -> dict[int, SummarizedStory]:
        if not story_ids:
            return {}
        placeholders = ",".join("?" for _ in story_ids)
        rows = self.conn.execute(
            f"SELECT * FROM summarized WHERE story_id IN ({placeholders})",
            tuple(story_ids),
        ).fetchall()
        return {int(row["story_id"]): _row_to_summarized(row) for row in rows}

    def get_rebuild_candidates(self, window_key: str) -> list[Candidate]:
        """Return summarized selected stories for window_key, falling back to all summarized."""
        rows = self.conn.execute(
            """
            SELECT c.*
            FROM candidates c
            JOIN filtered f ON f.story_id = c.story_id
            JOIN summarized s ON s.story_id = c.story_id
            WHERE c.window_key = ? AND f.selected = 1
            ORDER BY f.final_rank ASC, c.story_id ASC
            """,
            (window_key,),
        ).fetchall()
        if rows:
            return [_row_to_candidate(row) for row in rows]

        fallback_rows = self.conn.execute(
            """
            SELECT c.*
            FROM candidates c
            JOIN summarized s ON s.story_id = c.story_id
            LEFT JOIN filtered f ON f.story_id = c.story_id
            ORDER BY COALESCE(f.final_rank, 999999) ASC, c.points DESC, c.story_id ASC
            """
        ).fetchall()
        return [_row_to_candidate(row) for row in fallback_rows]

    def get_chapters(self, cluster_key: str) -> list[ChapterSpec] | None:
        ch_rows = self.conn.execute(
            """
            SELECT chapter_number, title, subtitle
            FROM chapters
            WHERE cluster_key = ?
            ORDER BY chapter_number ASC
            """,
            (cluster_key,),
        ).fetchall()
        if not ch_rows:
            return None

        entry_rows = self.conn.execute(
            """
            SELECT chapter_number, story_id
            FROM chapter_entries
            WHERE cluster_key = ?
            ORDER BY chapter_number ASC, position ASC
            """,
            (cluster_key,),
        ).fetchall()
        entries_by_chapter: dict[int, list[int]] = {}
        for row in entry_rows:
            ch_num = int(row["chapter_number"])
            entries_by_chapter.setdefault(ch_num, []).append(int(row["story_id"]))

        chapters: list[ChapterSpec] = []
        for row in ch_rows:
            ch_num = int(row["chapter_number"])
            story_ids = entries_by_chapter.get(ch_num, [])
            if not story_ids:
                return None
            chapters.append(
                ChapterSpec(
                    chapter_number=ch_num,
                    title=str(row["title"]),
                    subtitle=str(row["subtitle"]),
                    story_ids=story_ids,
                )
            )
        return chapters

    def save_chapters(
        self,
        cluster_key: str,
        chapters: Sequence[ChapterSpec],
        model_name: str,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute("DELETE FROM chapter_entries WHERE cluster_key = ?", (cluster_key,))
        self.conn.execute("DELETE FROM chapters WHERE cluster_key = ?", (cluster_key,))
        self.conn.executemany(
            """
            INSERT INTO chapters (
                cluster_key, chapter_number, title, subtitle, model_name, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (cluster_key, ch.chapter_number, ch.title, ch.subtitle, model_name, now)
                for ch in chapters
            ],
        )
        entry_params: list[tuple[str, int, int, int]] = []
        for ch in chapters:
            for pos, story_id in enumerate(ch.story_ids, start=1):
                entry_params.append((cluster_key, ch.chapter_number, story_id, pos))
        self.conn.executemany(
            """
            INSERT INTO chapter_entries (cluster_key, chapter_number, story_id, position)
            VALUES (?, ?, ?, ?)
            """,
            entry_params,
        )
        self.conn.commit()
