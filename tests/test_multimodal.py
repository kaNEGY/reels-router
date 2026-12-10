import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from reels_router.llm_worker import handle_llm
from reels_router.multimodal import extract_multimodal, parse_extraction
from reels_router.providers import ModelResult, OpenAICompatible, ProviderError
from reels_router.repository import Repository


def payload(evidence):
    return {'regions': [], 'places': [{'name': 'Cafe A', 'kind': 'restaurant',
            'description': 'Кафе с вывески', 'evidence': evidence,
            'author_tips': [{'text': 'приходить утром', 'source_id': 'text', 'quote': 'несуществующая цитата'}]}]}


def test_visual_claim_is_not_verified_text_or_address(tmp_path):
    data = payload([{'source_id': 'f', 'observation': 'Sign Cafe A', 'visible_text': 'Cafe A'}])
    result = parse_extraction(json.dumps(data), [], [{'id': 'f', 'time_s': 12}])
    p = result['places'][0]
    assert p['evidence'][0]['time_s'] == 12
    assert p['evidence'][0]['verification'] == 'model_visual_claim'
    assert p['author_tips'] == []
    assert 'address' not in p and p['status'] == 'needs_geocoding'


def test_rejects_unknown_frame_and_fabricated_text():
    data = payload([{'source_id': 'missing', 'observation': 'sign'},
                    {'source_id': 'text', 'quote': 'Not in source'}])
    result = parse_extraction(json.dumps(data), [{'id': 'text', 'kind': 'caption', 'text': 'Cafe A'}], [])
    assert result['places'] == [] and result['rejected_places'] == 1


@pytest.mark.anyio
async def test_request_sends_real_jpeg_bytes_and_timestamps(tmp_path):
    frames = []
    for i in range(4):
        path = tmp_path / f'{i}.jpg'
        path.write_bytes(b'\xff\xd8\xff' + bytes([i]))
        frames.append({'id': f'f{i}', 'time_s': i * 3, 'path': path})
    def handler(request):
        body = json.loads(request.content)
        content = body['messages'][0]['content']
        images = [c for c in content if c['type'] == 'image_url']
        assert len(images) == 3
        assert all(i['image_url']['url'].startswith('data:image/jpeg;base64,/9j/') for i in images)
        assert any('time_s=6' in c.get('text', '') for c in content)
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps({'places': [], 'regions': []})}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatible(client, 'https://provider.example/v1', 'secret', 'vision', 'test')
        result = await extract_multimodal(provider, [], frames)
    assert len(result['frames_used']) == 3


@pytest.mark.anyio
async def test_oversize_split_preserves_all_frames(tmp_path):
    frames = []
    for i in range(3):
        p = tmp_path / f'{i}.jpg'
        p.write_bytes(b'jpeg')
        frames.append({'id': f'f{i}', 'path': p, 'time_s': i})
    calls = []
    class Provider:
        async def describe_many(self, prompt, selected):
            calls.append([f['id'] for f in selected])
            if len(selected) > 1:
                raise ProviderError('large', 413)
            data = payload([{'source_id': selected[0]['id'], 'observation': 'Cafe A'}])
            return ModelResult(json.dumps(data), 'vision', 'test')
    result = await extract_multimodal(Provider(), [], frames)
    assert len(calls) == 4
    assert len(result['places']) == 1 and len(result['places'][0]['evidence']) == 3
    assert result['visual_status'] == 'used_split_requests'


@pytest.mark.anyio
async def test_ten_frames_reach_model_in_rank_order(tmp_path):
    frames = []
    for i in range(10):
        path = tmp_path / f'{i}.jpg'
        path.write_bytes(b'jpeg')
        frames.append({'id': f'f{i}', 'path': path, 'time_s': i})
    calls = []

    class Provider:
        async def describe_many(self, prompt, selected):
            calls.append([f['id'] for f in selected])
            return ModelResult(json.dumps(payload([{'source_id': selected[0]['id'],
                                                    'observation': 'Cafe A'}])), 'vision', 'test')

    result = await extract_multimodal(Provider(), [], frames, top_n=10)
    assert calls == [['f0', 'f1', 'f2', 'f3', 'f4', 'f5'], ['f6', 'f7', 'f8', 'f9']]
    assert [frame['id'] for frame in result['frames_used']] == [f'f{i}' for i in range(10)]
    assert [e['source_id'] for e in result['places'][0]['evidence']] == ['f0', 'f6']


@pytest.mark.anyio
async def test_worker_downloads_ranked_top3_and_uses_joint_extractor(tmp_path):
    ids = [str(uuid4()) for _ in range(6)]
    records = [{'id': ids[0], 'kind': 'metadata', 'bucket': 'b', 'object_key': 'meta.json'},
               {'id': ids[1], 'kind': 'frames_manifest', 'bucket': 'b', 'object_key': 'manifest.json'}]
    records += [{'id': ids[i+2], 'kind': f'frame_{i+1}', 'bucket': 'b', 'object_key': f'{i}.jpg'} for i in range(4)]
    data = {'meta.json': json.dumps({'description': 'Cafe A in Tokyo'}).encode(),
            'manifest.json': json.dumps({'diverse': [{'frame': f'{i}.jpg', 'time_s': i*4} for i in (2, 0, 3, 1)]}).encode()}
    data.update({f'{i}.jpg': b'\xff\xd8\xff' for i in range(4)})
    class Storage:
        async def download(self, bucket, key, path):
            path.write_bytes(data[key])
        async def upload(self, job, video, stage, files):
            self.output = json.loads(files['place_mentions'].read_text(encoding='utf-8'))
            return []
    class Provider:
        async def describe_many(self, prompt, frames):
            assert 'Cafe A in Tokyo' in prompt
            assert [f['time_s'] for f in frames] == [8, 0, 12]
            assert all(f['path'].read_bytes() for f in frames)
            body = payload([{'source_id': frames[0]['id'], 'observation': 'Cafe A sign'}])
            return ModelResult(json.dumps(body), 'vision', 'test')
    event = {k: str(uuid4()) for k in ('event_id', 'job_id', 'video_id', 'stage_id')}
    event.update(type='llm.requested', schema_version=1)
    repo = SimpleNamespace(artifacts_input=AsyncMock(return_value=(None, records)), finish_frames=AsyncMock())
    storage = Storage()
    await handle_llm(event, repo, storage, SimpleNamespace(scratch_dir=tmp_path, extraction_top_n=3), Provider())
    assert storage.output['visual_status'] == 'used'
    assert storage.output['places'][0]['evidence'][0]['source_id'] == ids[4]
    assert repo.finish_frames.await_args.kwargs == {'kind': 'llm'}


@pytest.mark.anyio
async def test_worker_runs_advice_on_extracted_places(tmp_path):
    ids = [str(uuid4()) for _ in range(3)]
    records = [{'id': ids[0], 'kind': 'metadata', 'bucket': 'b', 'object_key': 'meta.json'},
               {'id': ids[1], 'kind': 'frames_manifest', 'bucket': 'b', 'object_key': 'manifest.json'},
               {'id': ids[2], 'kind': 'frame_1', 'bucket': 'b', 'object_key': 'frame.jpg'}]
    data = {'meta.json': json.dumps({'description': 'Cafe A: проверьте цены'}).encode(),
            'manifest.json': json.dumps({'diverse': [{'frame': 'frame.jpg', 'time_s': 2}]}).encode(),
            'frame.jpg': b'jpeg'}

    class Storage:
        async def download(self, bucket, key, path):
            path.write_bytes(data[key])
        async def upload(self, job, video, stage, files):
            self.output = json.loads(files['place_mentions'].read_text(encoding='utf-8'))
            return []

    class Vision:
        async def describe_many(self, prompt, frames):
            return ModelResult(json.dumps(payload([{'source_id': frames[0]['id'], 'observation': 'Cafe A'}])),
                               'vision', 'test')

    class Advice:
        async def generate(self, prompt):
            assert 'Cafe A' in prompt and 'caption:0' in prompt
            body = {'items': [{'place_ref': 'p0', 'type': 'caution', 'action_scope': 'shopping',
                               'action': 'Проверить цены', 'condition': None, 'alternative_to': None,
                               'source_ids': ['caption:0']}]}
            return ModelResult(json.dumps(body), 'model', 'test', {'total_tokens': 10})

    event = {k: str(uuid4()) for k in ('event_id', 'job_id', 'video_id', 'stage_id')}
    event.update(type='llm.requested', schema_version=1)
    repo = SimpleNamespace(artifacts_input=AsyncMock(return_value=(None, records)), finish_frames=AsyncMock())
    storage = Storage()
    await handle_llm(event, repo, storage, SimpleNamespace(scratch_dir=tmp_path, extraction_top_n=10), Vision(), Advice())
    assert storage.output['author_advice']['items'][0]['evidence'][0]['quote'] == 'Cafe A: проверьте цены'
    assert repo.finish_frames.await_args.kwargs == {'kind': 'llm'}


@pytest.mark.anyio
@pytest.mark.parametrize('asr_enabled', [True, False])
async def test_coordinator_skips_duplicate_vlm_and_forwards_frames(asr_enabled):
    from contextlib import asynccontextmanager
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
                return asr_enabled
            if "llm.requested" in sql:
                return False
            raise AssertionError(sql)
        async def fetch(self, sql, *args):
            if 'kind,status' in sql:
                return [{'kind': 'frames', 'status': 'completed'}] + ([{'kind': 'asr', 'status': 'completed'}] if asr_enabled else [])
            assert 'frame_[0-9]+' in sql and 'frames_manifest' in args[1]
            return [{'id': 'frame-id'}, {'id': 'metadata-id'}, {'id': 'manifest-id'}]
        async def execute(self, sql, *args):
            self.writes.append(args)
    conn = Connection()
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn
    event = {k: str(uuid4()) for k in ('event_id', 'job_id', 'video_id', 'stage_id')}
    event.update(type='frames.completed', schema_version=1)
    repo = Repository(Pool(), 'media', 'events')
    assert await repo.coordinate(event, 'frames', 'asr' if asr_enabled else None, 'vlm', 'llm', 'geo')
    assert len(conn.writes) == 1 and conn.writes[0][1] == 'llm'
    command = json.loads(conn.writes[0][3])
    assert command['artifact_ids'] == ['frame-id', 'metadata-id', 'manifest-id']


@pytest.mark.anyio
@pytest.mark.parametrize('frame_status,asr_topic,asr_status', [
    ('failed', 'asr', 'completed'), ('completed', 'asr', 'failed'), ('completed', None, None),
])
async def test_failed_or_unavailable_required_stage_stops_extraction(frame_status, asr_topic, asr_status):
    from contextlib import asynccontextmanager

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
            raise AssertionError(sql)
        async def fetch(self, sql, *args):
            return ([{'kind': 'frames', 'status': frame_status}]
                    + ([{'kind': 'asr', 'status': asr_status}] if asr_status else []))
        async def execute(self, sql, *args):
            self.writes.append(sql)
    conn = Connection()
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn
    event = {k: str(uuid4()) for k in ('event_id', 'job_id', 'video_id', 'stage_id')}
    event.update(type='frames.completed', schema_version=1)
    assert await Repository(Pool(), 'media', 'events').coordinate(event, 'frames', asr_topic, 'vlm', 'llm', 'geo')
    assert any("status='partial'" in sql for sql in conn.writes)
    assert not any('outbox' in sql for sql in conn.writes)
