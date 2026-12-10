import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from reels_router.main import make_extraction_providers, resolve_llm_config
from reels_router.providers import ProviderError
from reels_router.repository import Repository
from reels_router.settings import Settings
from reels_router.two_stage import read_group


@pytest.fixture(autouse=True)
def clean_profile_env(monkeypatch):
    for key in ("LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
                "GLM_PROVIDER", "GLM_BASE_URL", "GLM_API_KEY", "GLM_MODEL",
                "GLM_EXPECTED_MODEL", "GLM_TEMPERATURE", "GLM_TOP_P", "GLM_REASONING_EFFORT"):
        monkeypatch.delenv(key, raising=False)


def settings(**overrides):
    return Settings(_env_file=None, glm_base_url='https://example.test/v1',
                    glm_api_key='test-key', glm_model='endpoint-id', **overrides)


def test_glm_profile_is_explicit_and_partial_or_conflicting_settings_fail():
    assert resolve_llm_config(settings()) == 'glm'
    with pytest.raises(RuntimeError, match='GLM_'):
        resolve_llm_config(Settings(_env_file=None, glm_model='endpoint-id'))
    with pytest.raises(RuntimeError, match='один профиль'):
        resolve_llm_config(settings(llm_provider='other', llm_base_url='https://other.test',
                                    llm_api_key='test', llm_model='other-model'))


@pytest.mark.anyio
async def test_all_glm_stages_use_same_explicit_profile_without_implicit_limit(tmp_path):
    requests = []
    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={'model': 'glm-5.3-flash', 'choices': [{'message': {'content': '{}'}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        visual, advice, text = make_extraction_providers(client, settings(), 'glm')
        image = tmp_path / 'frame.jpg'
        image.write_bytes(b'\xff\xd8\xffimage')
        result = await visual.describe_many('prompt', [{'id': 'frame-1', 'time_s': 1, 'path': image}])
        await text.generate('prompt')
        await advice.generate('prompt')
    assert result.model == 'glm-5.3-flash'
    assert len(requests) == 3
    for payload in requests:
        assert payload['model'] == 'endpoint-id'
        assert payload['temperature'] == 1 and payload['top_p'] == 0.95
        assert payload['reasoning_effort'] == 'high'
        assert payload['response_format'] == {'type': 'json_object'}
        assert 'max_completion_tokens' not in payload


@pytest.mark.anyio
@pytest.mark.parametrize('actual', ['wrong-model', None])
async def test_glm_rejects_missing_or_different_actual_model(actual):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={'model': actual, 'choices': [{'message': {'content': '{}'}}]}))) as client:
        provider, _, _ = make_extraction_providers(client, settings(), 'glm')
        with pytest.raises(ProviderError, match='неожиданную модель'):
            await provider.generate('prompt')


@pytest.mark.anyio
async def test_glm_rate_limit_is_not_retried():
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(429)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider, _, _ = make_extraction_providers(client, settings(), 'glm')
        with pytest.raises(ProviderError):
            await provider.generate('prompt')
    assert len(calls) == 1


@pytest.mark.anyio
async def test_coordinator_starts_llm_without_vlm_after_asr_and_frames():
    class Connection:
        def __init__(self):
            self.writes = []
        @asynccontextmanager
        async def transaction(self):
            yield self
        async def fetchval(self, sql, *args):
            if 'processed_messages' in sql or 'FOR UPDATE' in sql:
                return uuid4()
            if "a.kind='audio'" in sql:
                return True
            if 'llm.requested' in sql:
                return False
            raise AssertionError(sql)
        async def fetch(self, sql, *args):
            if 'kind,status' in sql:
                return [{'kind': 'frames', 'status': 'completed'}, {'kind': 'asr', 'status': 'completed'}]
            return [{'id': 'frame-id'}, {'id': 'transcript-id'}]
        async def execute(self, sql, *args):
            self.writes.append(args)
    conn = Connection()
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn
    event = {k: str(uuid4()) for k in ('event_id', 'job_id', 'video_id', 'stage_id')}
    event.update(type='frames.completed', schema_version=1)
    assert await Repository(Pool(), 'media', 'events').coordinate(event, 'frames', 'asr', None, 'llm', 'geo')
    assert len(conn.writes) == 1 and conn.writes[0][1] == 'llm'
    assert json.loads(conn.writes[0][3])['artifact_ids'] == ['frame-id', 'transcript-id']


@pytest.mark.anyio
@pytest.mark.parametrize('status,body', [
    (413, {}),
    (200, {'model': 'glm-5.3-flash', 'choices': [{'finish_reason': 'length', 'message': {'content': ''}}]}),
])
async def test_glm_does_not_split_and_retry_failed_visual_group(tmp_path, status, body):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(status, json=body)
    frames = []
    for i in range(2):
        path = tmp_path / f'{i}.jpg'
        path.write_bytes(b'\xff\xd8\xffimage')
        frames.append({'id': str(i), 'time_s': i, 'path': path})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        visual, _, _ = make_extraction_providers(client, settings(), 'glm')
        with pytest.raises(ProviderError):
            await read_group(visual, frames)
    assert len(calls) == 1
