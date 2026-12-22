"""Сохранённое предсказание и живой инференс на одном подготовленном Reel."""

import asyncio
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .experiment_contract import Evidence, ForwardRequest, ForwardResponse, PlacePrediction
from .experiment_evaluation import DATASET, FIXTURE
from .providers import OpenAICompatible, ProviderError
from .two_stage import extract_two_stage


class ForwardUnavailable(Exception):
    """Нет провайдера или входных артефактов, либо вызов завершился ошибкой."""


class SavedForward(BaseModel):
    request: ForwardRequest
    response: ForwardResponse


class ResearchForward:
    def __init__(
        self, provider: OpenAICompatible | None, top_n: int,
        *, fixture: Path = FIXTURE, dataset: Path = DATASET,
    ) -> None:
        self.provider = provider
        self.top_n = top_n
        self.fixture = fixture
        self.dataset = dataset

    async def forward(self, body: ForwardRequest) -> ForwardResponse:
        try:
            saved = await asyncio.to_thread(self.read_saved)
            if (body.publication, body.model_id) != (saved.publication, saved.model_id):
                raise KeyError(body.publication)
            if body.mode == "saved":
                return saved

            provider = self.provider
            if provider is None:
                raise ForwardUnavailable
            post, frames = await asyncio.to_thread(self.read_live_input, body.publication)
            async with asyncio.timeout(120):
                result = await extract_two_stage(  # type: ignore[no-untyped-call]
                    provider, provider, post["metadata"], post["transcript"], frames, self.top_n,
                )
        except (OSError, ValueError, ProviderError):
            raise ForwardUnavailable from None

        return ForwardResponse(
            publication=body.publication,
            model_id=result["model"],
            source="live",
            places=[
                PlacePrediction(name=place["name"], evidence=[
                    Evidence(
                        source_id=item["source_id"],
                        quote=item["quote"],
                        time_s=item.get("time_s", item.get("start_s")),
                    )
                    for item in place["evidence"]
                ])
                for place in result["places"]
            ],
        )

    def read_saved(self) -> ForwardResponse:
        payload = json.loads(self.fixture.read_bytes())
        return SavedForward.model_validate(payload["forward"]).response

    def read_live_input(self, publication: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        payload = json.loads(self.dataset.read_bytes())
        post = next((p for p in payload["publications"] if p["shortcode"] == publication), None)
        if post is None or not post["frames"]:
            raise ForwardUnavailable
        root = self.dataset.parent.resolve()
        frames = []
        for frame in post["frames"][:self.top_n]:
            path = (root / frame["path"]).resolve()
            if not path.is_relative_to(root):
                raise ForwardUnavailable
            with path.open("rb") as image:
                if image.read(3) != b"\xff\xd8\xff":
                    raise ForwardUnavailable
            frames.append({
                "id": f"frame:{frame['rank']}", "path": path,
                "time_s": frame["time_s"], "rank": frame["rank"],
            })
        return post, frames
