"""Shared pytest fixtures and offline mocks for hn-anthology."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import TypeVar, cast

import httpx
import pytest
from pydantic import BaseModel

from hn_anthology.db import AnthologyDB
from hn_anthology.llm import AnthologyLLM
from hn_anthology.models import (
    ChapterSpec,
    ClusteringResponse,
    DedupeSelectionResponse,
    HumanizedProse,
    ScoringBatchResponse,
    SynthesizedEntry,
    TokenUsage,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"
TModel = TypeVar("TModel", bound=BaseModel)


def load_fixture_json(name: str) -> dict[str, object]:
    raw = (FIXTURES_DIR / name).read_text(encoding="utf-8")
    return cast(dict[str, object], json.loads(raw))


def load_fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class FakeStructuredGenerator:
    """Deterministic offline StructuredGenerator backed by tests/fixtures/llm_responses.json."""

    def __init__(self, responses: dict[str, object] | None = None) -> None:
        self._responses = responses or load_fixture_json("llm_responses.json")
        self.calls: list[tuple[str, type[BaseModel]]] = []

    def generate_structured(
        self,
        model: str,
        prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, TokenUsage]:
        self.calls.append((model, schema))
        usage = TokenUsage(input_tokens=500, output_tokens=200, cost_usd=0.0025)

        if schema is ScoringBatchResponse:
            scoring_obj = ScoringBatchResponse.model_validate({"scores": self._responses["scores"]})
            return cast(TModel, scoring_obj), usage

        if schema is DedupeSelectionResponse:
            dedupe_obj = DedupeSelectionResponse.model_validate(
                {"selected": self._responses["dedupe_selected"]}
            )
            return cast(TModel, dedupe_obj), usage

        if schema is SynthesizedEntry:
            syntheses = cast(dict[str, object], self._responses["syntheses"])
            matched_id = _infer_story_id_from_prompt(prompt, syntheses)
            synth_obj = SynthesizedEntry.model_validate(syntheses[matched_id])
            return cast(TModel, synth_obj), usage

        if schema is ClusteringResponse:
            raw_chapters = cast(list[dict[str, object]], self._responses["chapters"])
            chapters = [ChapterSpec.model_validate(ch) for ch in raw_chapters]
            cluster_obj = ClusteringResponse(chapters=chapters)
            return cast(TModel, cluster_obj), usage

        if schema is HumanizedProse:
            prose_obj = HumanizedProse.model_validate(self._responses["humanized_prose"])
            return cast(TModel, prose_obj), usage

        raise AssertionError(f"Unexpected schema requested in FakeStructuredGenerator: {schema}")


def _infer_story_id_from_prompt(prompt: str, syntheses: dict[str, object]) -> str:
    if "Why SQLite Scales" in prompt and "1001" in syntheses:
        return "1001"
    if "Hidden Cost of Distributed Microservices" in prompt and "1003" in syntheses:
        return "1003"
    if "Mechanical Sympathy" in prompt and "1004" in syntheses:
        return "1004"
    if "10-year career" in prompt and "2001" in syntheses:
        return "2001"
    return next(iter(syntheses.keys()))


@pytest.fixture
def tmp_db(tmp_path: Path) -> Iterator[AnthologyDB]:
    db = AnthologyDB(tmp_path / "test_anthology.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def fake_generator() -> FakeStructuredGenerator:
    return FakeStructuredGenerator()


@pytest.fixture
def fake_llm(fake_generator: FakeStructuredGenerator) -> AnthologyLLM:
    return AnthologyLLM(fake_generator)


@pytest.fixture
def mock_algolia_transport() -> tuple[httpx.MockTransport, list[str]]:
    stories_json = load_fixture_json("algolia_stories.json")
    ask_json = load_fixture_json("algolia_ask_hn.json")
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        tags = request.url.params.get("tags", "")
        if tags == "ask_hn":
            return httpx.Response(200, json=ask_json)
        return httpx.Response(200, json=stories_json)

    return httpx.MockTransport(handler), seen_urls


@pytest.fixture
def mock_firebase_transport() -> tuple[httpx.MockTransport, list[str]]:
    items = load_fixture_json("firebase_items.json")
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        match = re.search(r"/item/(\d+)\.json$", request.url.path)
        if not match:
            return httpx.Response(404)
        item_id = match.group(1)
        payload = items.get(item_id)
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler), seen_urls


@pytest.fixture
def mock_article_transport() -> tuple[httpx.MockTransport, list[str]]:
    good_html = load_fixture_text("article_good.html")
    paywall_html = load_fixture_text("article_paywall.html")
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if "systemsblog.example" in url:
            return httpx.Response(
                200,
                text=good_html,
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        if "paywalled.example" in url:
            return httpx.Response(
                200,
                text=paywall_html,
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        if "forbidden.example" in url:
            return httpx.Response(403, text="Forbidden")
        if "missing.example" in url:
            return httpx.Response(404, text="Not Found")
        return httpx.Response(404, text="Unknown fixture URL")

    return httpx.MockTransport(handler), seen_urls
