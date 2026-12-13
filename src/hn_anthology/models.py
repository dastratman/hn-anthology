"""Pydantic LLM schemas, domain dataclasses, and model pricing constants."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, cast

from pydantic import BaseModel, Field

MODEL_STAGE1_SCORE = "gemini-3.5-flash-lite"
MODEL_STAGE1_DEDUPE = "gemini-3.5-flash"
MODEL_STAGE3_SYNTHESIS = "gemini-3.8-flash"
MODEL_STAGE4_CLUSTER = "gemini-3.5-flash"
PROMPT_VERSION = "v2-humanized"

# USD per 1,000,000 tokens (Gemini API Standard Tier)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.30, 2.50),
    "gemini-3.8-flash": (1.25, 10.00),
}

ExtractionStatus = Literal[
    "ok",
    "ask_hn",
    "self_post",
    "fallback_paywall",
    "fallback_pdf",
    "fallback_video",
    "fallback_non_article",
    "fallback_http_error",
    "fallback_extraction_failed",
]

EXTRACTION_LABELS: dict[ExtractionStatus, str] = {
    "ok": "Full Article + HN Discussion",
    "ask_hn": "Ask HN Discussion",
    "self_post": "HN Self-Post Discussion",
    "fallback_paywall": "HN-Thread-Only Synthesis (Paywalled Article)",
    "fallback_pdf": "HN-Thread-Only Synthesis (PDF Document)",
    "fallback_video": "HN-Thread-Only Synthesis (Video Link)",
    "fallback_non_article": "HN-Thread-Only Synthesis (Non-Article Link)",
    "fallback_http_error": "HN-Thread-Only Synthesis (Article Unavailable)",
    "fallback_extraction_failed": "HN-Thread-Only Synthesis (Extraction Unavailable)",
}


def is_fallback_status(status: ExtractionStatus) -> bool:
    """Return True when article content fell back to HN-thread-only synthesis."""
    return status.startswith("fallback_")


ExclusionReason = Literal[
    "none",
    "breaking_news",
    "big_tech_drama",
    "obituary",
    "funding_acquisition",
    "routine_release",
    "show_hn_promo",
    "low_signal",
]


class CandidateScore(BaseModel):
    story_id: int
    timelessness_score: int = Field(ge=1, le=5)
    insight_density_score: int = Field(ge=1, le=5)
    excluded: bool
    exclusion_reason: ExclusionReason
    topic_tag: str = Field(max_length=60)
    rationale: str = Field(max_length=240)


class ScoringBatchResponse(BaseModel):
    scores: list[CandidateScore]


class SelectedFinalist(BaseModel):
    story_id: int
    final_rank: int = Field(ge=1)
    dedupe_group: str = Field(max_length=60)


class DedupeSelectionResponse(BaseModel):
    selected: list[SelectedFinalist]


class StandoutQuote(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    quote: str = Field(min_length=20, max_length=1200)
    context: str = Field(max_length=200)


class SynthesizedEntry(BaseModel):
    read_original_verdict: Literal["Summary Sufficient", "Must-Read Original"]
    read_original_reason: str = Field(min_length=10, max_length=300)
    summary_paragraphs: list[str] = Field(min_length=2, max_length=4)
    core_takeaways: list[str] = Field(min_length=3, max_length=5)
    counterargument_steelman: str = Field(min_length=30, max_length=1200)
    standout_quotes: list[StandoutQuote] = Field(min_length=0, max_length=4)
    theme_keywords: list[str] = Field(min_length=2, max_length=4)


class HumanizedProse(BaseModel):
    read_original_reason: str = Field(min_length=10, max_length=300)
    summary_paragraphs: list[str] = Field(min_length=2, max_length=4)
    core_takeaways: list[str] = Field(min_length=3, max_length=5)
    counterargument_steelman: str = Field(min_length=30, max_length=1200)


class ChapterSpec(BaseModel):
    chapter_number: int = Field(ge=1)
    title: str = Field(min_length=3, max_length=100)
    subtitle: str = Field(min_length=10, max_length=260)
    story_ids: list[int] = Field(min_length=1)


class ClusteringResponse(BaseModel):
    chapters: list[ChapterSpec] = Field(min_length=1, max_length=8)


@dataclass(frozen=True)
class Candidate:
    story_id: int
    title: str
    url: str | None
    normalized_url: str | None
    domain: str
    author: str
    points: int
    num_comments: int
    created_at_i: int
    created_at_iso: str
    is_ask_hn: bool
    story_text: str | None
    window_key: str
    discovered_at: str


@dataclass(frozen=True)
class FilteredCandidate:
    story_id: int
    timelessness_score: int
    insight_density_score: int
    composite_score: float
    excluded: bool
    exclusion_reason: ExclusionReason
    topic_tag: str
    rationale: str
    dedupe_group: str | None
    selected: bool
    final_rank: int | None
    model_name: str
    scored_at: str


@dataclass
class CommentNode:
    id: int
    by: str
    text: str
    time: int
    depth: int
    children: list[CommentNode] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "by": self.by,
            "text": self.text,
            "time": self.time,
            "depth": self.depth,
            "children": [child.to_dict() for child in self.children],
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> CommentNode:
        raw_children = data.get("children", [])
        children: list[CommentNode] = []
        if isinstance(raw_children, list):
            for child in raw_children:
                if isinstance(child, dict):
                    children.append(cls.from_dict(cast(dict[str, object], child)))
        return cls(
            id=int(cast(int, data["id"])),
            by=str(data["by"]),
            text=str(data["text"]),
            time=int(cast(int, data.get("time", 0))),
            depth=int(cast(int, data.get("depth", 1))),
            children=children,
        )


@dataclass(frozen=True)
class FetchedStory:
    story_id: int
    extraction_status: ExtractionStatus
    extraction_note: str | None
    http_status: int | None
    final_url: str | None
    article_text: str | None
    article_word_count: int
    comments: list[CommentNode]
    comment_count: int
    fetched_at: str


@dataclass(frozen=True)
class SummarizedStory:
    story_id: int
    entry: SynthesizedEntry
    model_name: str
    prompt_version: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    summarized_at: str


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cost_usd=self.cost_usd + other.cost_usd,
        )


@dataclass(frozen=True)
class CostEstimate:
    model_name: str
    total_stories: int
    cached_stories: int
    uncached_stories: int
    est_input_tokens: int
    est_output_tokens: int
    est_synthesis_cost_usd: float
    est_cluster_cost_usd: float

    @property
    def est_total_cost_usd(self) -> float:
        return self.est_synthesis_cost_usd + self.est_cluster_cost_usd


@dataclass(frozen=True)
class EntryRenderData:
    candidate: Candidate
    fetched: FetchedStory
    summarized: SummarizedStory


@dataclass(frozen=True)
class ChapterRenderData:
    chapter_number: int
    title: str
    subtitle: str
    entries: list[EntryRenderData]


def calculate_cost_usd(model_name: str, input_tokens: int, output_tokens: int) -> float:
    """Calculate USD cost for a Gemini call using configured per-1M token pricing."""
    in_rate, out_rate = MODEL_PRICING_PER_1M.get(model_name, (1.25, 10.00))
    return (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0


def compute_composite_score(timelessness_score: int, insight_density_score: int) -> float:
    """Compute weighted composite score (60% timelessness, 40% insight density)."""
    return round(0.6 * timelessness_score + 0.4 * insight_density_score, 3)


def count_comment_nodes(nodes: list[CommentNode]) -> int:
    """Count total comments in a pruned comment tree."""
    return sum(1 + count_comment_nodes(node.children) for node in nodes)
