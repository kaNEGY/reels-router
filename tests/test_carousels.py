import json
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from reels_router import carousel
from reels_router import media
from reels_router.asr_worker import handle_asr
from reels_router.frames_worker import handle_frames
from reels_router.llm_worker import handle_llm
from reels_router.main import app
from reels_router.media import prepare
from reels_router.providers import ModelResult, ProviderError, ProviderOutputLimit
from reels_router.repository import Repository
from reels_router.settings import Settings


@pytest.mark.anyio
async def test_submission_accepts_reel_and_normalizes_carousel(monkeypatch):
    create = AsyncMock(return_value=({"id": uuid4(), "status": "queued"}, True))
    monkeypatch.setattr(app.state, "repository", SimpleNamespace(create=create), raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/jobs", json={"urls": [
            "https://instagram.com/reel/abc/",
            "https://instagram.com/p/carousel/?img_index=2",
        ]})
    assert response.status_code == 202
    assert create.await_args.args[0].urls == [
        "https://www.instagram.com/reel/abc/", "https://www.instagram.com/p/carousel/",
    ]


@pytest.mark.anyio
async def test_carousel_media_resizes_and_keeps_each_slide(monkeypatch, tmp_path):
    images = []
    for size in [(45, 80), (160, 90)]:
        image = BytesIO()
        Image.new("RGB", size).save(image, format="PNG")
        images.append(image.getvalue())
    metadata = {"media_type": "carousel", "description": "Places", "slide_count": 2}
    monkeypatch.setattr(carousel, "_read_post", lambda code: (metadata, ["first", "second"]))
    download = AsyncMock(side_effect=images)
    monkeypatch.setattr(carousel, "_download_image", download)
    files = await prepare("https://www.instagram.com/p/example/", tmp_path, Settings(carousel_max_side=80))
    assert set(files) == {"metadata", "slides_manifest", "slide_01", "slide_02"}
    assert download.await_args_list[1].args[2] == download.await_args_list[0].args[2] - len(images[0])
    assert json.loads(files["metadata"].read_text(encoding="utf-8")) == metadata
    manifest = json.loads(files["slides_manifest"].read_text())["slides"]
    assert [slide["slide_index"] for slide in manifest] == [1, 2]
    with Image.open(files["slide_01"]) as first, Image.open(files["slide_02"]) as second:
        assert (first.size, second.size) == ((45, 80), (80, 45))
        assert first.format == second.format == "JPEG"


@pytest.mark.anyio
async def test_mixed_carousel_workers_preserve_slide_and_audio_evidence(monkeypatch, tmp_path):
    photo = BytesIO()
    Image.new("RGB", (10, 10)).save(photo, format="JPEG")
    metadata = {"id": "test-car", "media_type": "carousel", "slide_count": 2, "description": "Trip"}
    monkeypatch.setattr(carousel, "_read_post", lambda _: (metadata, ["photo", ("video", "video")]))
    monkeypatch.setattr(carousel, "_download_image", AsyncMock(side_effect=[photo.getvalue(), b"video"]))

    async def prepare_video(video, folder, settings):
        assert video.read_bytes() == b"video"
        audio = folder / "audio.flac"
        audio.write_bytes(b"audio")
        return 2.0, {"video": video, "audio": audio}

    monkeypatch.setattr(media, "prepare_video_file", prepare_video)
    class Ranker:
        def rank_video(self, video, top_k):
            assert video.read_bytes() == b"video"
            (self.output_dir / "selected.jpg").write_bytes(photo.getvalue())
            (self.output_dir / "results.json").write_text(json.dumps({
                "diverse": [{"frame": "selected.jpg", "time_s": 1.0, "rank": 3}],
            }), encoding="utf-8")
            return self.output_dir

    settings = SimpleNamespace(scratch_dir=str(tmp_path), stage_timeout_seconds=60, max_download_bytes=2**20,
                               carousel_max_side=128, ranker=Ranker(), frame_top_k=10, extraction_top_n=10,
                               asr_max_bytes=2**20)
    files = await prepare("https://www.instagram.com/p/test-car/", tmp_path, settings)
    stored = {}

    class Storage:
        async def upload(self, job, video, stage, paths):
            for kind, path in paths.items():
                stored[kind] = path.read_bytes()
            return [{"id": str(uuid4()), "kind": k, "object_key": k, "bucket": "test"} for k in paths]

        async def download(self, bucket, key, path):
            Path(path).write_bytes(stored[key])

    storage = Storage()
    inputs = await storage.upload(None, None, None, files)
    repository = SimpleNamespace(artifacts_input=AsyncMock(return_value=(None, inputs)), finish_frames=AsyncMock())
    event = {key: str(uuid4()) for key in ("event_id", "job_id", "video_id", "stage_id")}
    event.update(schema_version=1, media_type="mixed_carousel")
    await handle_frames({**event, "type": "frames.requested"}, repository, storage, settings)
    ranked = repository.finish_frames.await_args.args[1]
    asr = SimpleNamespace(transcribe=AsyncMock(return_value=ModelResult("Museum", "whisper", "test")))
    await handle_asr({**event, "type": "asr.requested"}, repository, storage, settings, asr)
    transcripts = repository.finish_frames.await_args.args[1]
    photos = [row for row in inputs if row["kind"] in {"metadata", "slides_manifest", "slide_01"}]
    repository.artifacts_input.return_value = (None, photos + ranked + transcripts)

    class Visual:
        async def describe_many(self, prompt, frames):
            assert [(f["slide_index"], f.get("time_s"), f.get("rank")) for f in frames] == [
                (1, None, None), (2, 1.0, 3),
            ]
            return ModelResult(json.dumps({"frames": [
                {"id": frame["id"], "description": "street", "visible_text": []} for frame in frames
            ]}), "glm", "test")

    text = SimpleNamespace(generate=AsyncMock(return_value=ModelResult(
        '{"places":[{"name":"Museum","quote":"Museum","source_id":"slide:2:speech:0"}]}', "glm", "test",
    )))
    await handle_llm({**event, "type": "llm.requested"}, repository, storage, settings, Visual(), text_provider=text)
    result = json.loads(stored["place_mentions"])
    assert result["places"][0]["evidence"][0]["slide_index"] == 2
    assert result["places"][0]["evidence"][0]["shortcode"] == "test-car"


@pytest.mark.anyio
@pytest.mark.parametrize("batch_error", [ProviderError("Request too large", 413), ProviderOutputLimit("Truncated")])
async def test_carousel_sends_every_slide_to_llm_without_asr_or_gemma(tmp_path, batch_error):
    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchval(self, sql, *args):
            assert "processed_messages" in sql
            return uuid4()

        async def execute(self, sql, *args):
            self.topic, self.command = args[1], json.loads(args[3])

    conn = Connection()

    @asynccontextmanager
    async def acquire():
        yield conn

    records = [
        {"id": str(uuid4()), "kind": "metadata", "object_key": "meta.json", "bucket": "test"},
        {"id": str(uuid4()), "kind": "slides_manifest", "object_key": "slides.json", "bucket": "test"},
        *[
            {"id": str(uuid4()), "kind": f"slide_{n:02}", "object_key": f"{n:02}.jpg", "bucket": "test"}
            for n in range(1, 6)
        ],
    ]
    event = {key: str(uuid4()) for key in ("event_id", "job_id", "video_id", "stage_id")}
    event.update(type="media.completed", schema_version=1, media_type="carousel",
                 artifact_ids=[row["id"] for row in records])
    repo = Repository(SimpleNamespace(acquire=acquire), "media", "events")
    assert await repo.coordinate(event, "frames", "asr", "vlm", "llm", "geo")
    assert conn.topic == "llm" and conn.command["type"] == "llm.requested"
    assert conn.command["artifact_ids"] == event["artifact_ids"]

    content = {
        "meta.json": json.dumps({"media_type": "carousel", "description": "Five favorite spots",
                                 "slide_count": 5, "upload_date": "2026-12-01"}).encode(),
        "slides.json": json.dumps({"slides": [{"slide_index": n} for n in range(1, 6)]}).encode(),
    }

    class Storage:
        async def download(self, bucket, key, path):
            path.write_bytes(content.get(key, b"\xff\xd8\xff"))

        async def upload(self, job, video, stage, files):
            self.output = json.loads(files["place_mentions"].read_text(encoding="utf-8"))
            return []

    calls = []

    class Provider:
        async def describe_many(self, prompt, slides):
            assert "Five favorite spots" in prompt and "2026-12-01" in prompt
            calls.append([slide["slide_index"] for slide in slides])
            if len(slides) == 5:
                raise batch_error
            body = {"regions": [], "places": [{"name": "Museum", "evidence": [
                {"source_id": slide["id"], "observation": "Museum sign"} for slide in slides
            ]}]}
            return ModelResult(json.dumps(body), "vision", "test")

    llm_repo = SimpleNamespace(artifacts_input=AsyncMock(return_value=(None, records[::-1])),
                               finish_frames=AsyncMock())
    storage = Storage()
    await handle_llm(conn.command, llm_repo, storage, Settings(scratch_dir=str(tmp_path)), Provider())
    assert calls == [[1, 2, 3, 4, 5], [1], [2], [3], [4], [5]]
    assert [slide["slide_index"] for slide in storage.output["slides_used"]] == list(range(1, 6))
    evidence = storage.output["places"][0]["evidence"]
    assert [item["slide_index"] for item in evidence] == list(range(1, 6))
    assert all(item["kind"] == "slide" and item["verification"] == "model_visual_claim" for item in evidence)
    assert llm_repo.finish_frames.await_args.kwargs == {"kind": "llm"}
