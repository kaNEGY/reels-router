import json

import httpx
import pytest

from reels_router.experiment_contract import ForwardRequest
from reels_router.experiment_forward import ForwardUnavailable, ResearchForward
from reels_router.providers import OpenAICompatible


@pytest.mark.asyncio
async def test_live_forward_uses_caption_and_real_frame_payload(tmp_path):
    image = tmp_path / "01.jpg"
    image.write_bytes(b"\xff\xd8\xff")
    dataset = tmp_path / "dataset.json"
    dataset.write_text(json.dumps({"publications": [{
        "shortcode": "Deo6s-wMczX",
        "metadata": {"caption": "Visit Kyoto"},
        "transcript": {"text": "Visit Kyoto"},
        "frames": [{"path": "01.jpg", "rank": 1, "time_s": 2.0}],
    }]}), encoding="utf-8")

    messages = []

    def send(request):
        content = json.loads(request.content)["messages"][0]["content"]
        messages.append(content)
        if isinstance(content, list):
            assert content[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            result = {"frames": [{
                "id": "frame:1", "description": "Указатель", "visible_text": ["Kyoto"],
            }]}
        else:
            assert "Visit Kyoto" in content and "frame:1" in content
            result = {"places": [{"name": "Kyoto", "source_id": "frame:1", "quote": "Kyoto"}]}
        return httpx.Response(200, json={
            "model": "glm-5.3-flash", "choices": [{"message": {"content": json.dumps(result)}}],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        provider = OpenAICompatible(
            client, "https://test.invalid", "test-token", "test-model", "test",
            expected_model="glm-5.3-flash",
        )
        adapter = ResearchForward(provider, 10, dataset=dataset)
        request = ForwardRequest(publication="Deo6s-wMczX", model_id="glm-5.3-flash", mode="live")
        result = await adapter.forward(request)
        assert result.source == "live"
        assert result.places[0].name == "Kyoto"
        assert result.places[0].evidence[0].time_s == 2.0
        assert len(messages) == 2
        image.unlink()
        with pytest.raises(ForwardUnavailable):
            await adapter.forward(request)
        assert len(messages) == 2
