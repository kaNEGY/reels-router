import json

import pytest

from reels_router.providers import ModelResult, ProviderOutputLimit
from reels_router.two_stage import extract_two_stage, read_group


@pytest.mark.anyio
async def test_duplicate_frame_keeps_first_reading():
    class Visual:
        async def describe_many(self, prompt, group):
            return ModelResult(json.dumps({'frames': [
                {'id': 'f', 'description': 'first', 'visible_text': []},
                {'id': 'f', 'description': 'second', 'visible_text': []},
            ]}), 'model', 'test')
    readings, _ = await read_group(Visual(), [{'id': 'f', 'time_s': 1}])
    assert len(readings) == 1
    assert readings[0]['description'] == 'first'


@pytest.mark.anyio
async def test_two_stage_includes_all_frames_and_checks_literal_evidence(tmp_path):
    frames = []
    for i in range(10):
        path = tmp_path / f'{i}.jpg'
        path.write_bytes(b'jpeg')
        frames.append({'id': f'frame:{i}', 'time_s': i, 'path': path})
    calls = []
    class Visual:
        async def describe_many(self, prompt, group):
            calls.append([f['id'] for f in group])
            if len(group) == 4 and group[0]['id'] == 'frame:6':
                raise ProviderOutputLimit('length')
            readings = [{'id': f['id'], 'description': 'улица', 'visible_text': ['Cafe A']} for f in group]
            return ModelResult(json.dumps({'frames': readings}), 'model', 'test', {'total_tokens': 10})
    class Text:
        async def generate(self, prompt):
            assert all(f'frame:{i}' in prompt for i in range(10))
            return ModelResult(json.dumps({'places': [
                {'name': 'Cafe A', 'source_id': 'frame:9', 'quote': 'Cafe A'},
                {'name': 'Bad', 'source_id': 'caption', 'quote': 'invented'}]}), 'model', 'test')
    result = await extract_two_stage(Visual(), Text(), {'description': 'caption'}, {}, frames)
    assert len(result['frame_readings']) == 10
    assert calls == [['frame:0','frame:1','frame:2','frame:3','frame:4','frame:5'],
                     ['frame:6','frame:7','frame:8','frame:9'], ['frame:6'], ['frame:7'], ['frame:8'], ['frame:9']]
    assert result['places'][0]['evidence'][0]['time_s'] == 9
    assert result['places'][0]['evidence'][0]['verification'] == 'model_visual_claim'
    assert len(result['rejected_places']) == 1


@pytest.mark.anyio
async def test_two_stage_includes_all_carousel_photos(tmp_path):
    frames = []
    for i in range(1, 12):
        path = tmp_path / f'{i}.jpg'
        path.write_bytes(b'jpeg')
        frames.append({'id': f'slide:{i}', 'slide_index': i, 'path': path})
    calls = []
    class Visual:
        async def describe_many(self, prompt, group):
            calls.extend(f['id'] for f in group)
            return ModelResult(json.dumps({'frames': [{'id': f['id'], 'description': 'вид', 'visible_text': []}
                                                       for f in group]}), 'model', 'test')
    class Text:
        async def generate(self, prompt):
            return ModelResult('{"places": []}', 'model', 'test')
    result = await extract_two_stage(Visual(), Text(), {}, {}, frames, all_slides=True)
    assert calls == [f'slide:{i}' for i in range(1, 12)]
    assert [r['slide_index'] for r in result['frame_readings']] == list(range(1, 12))
