import json

import httpx
import pytest

from reels_router.author_advice import build_sources, build_input, parse_advice
from reels_router.multimodal import validate_frames
from reels_router.providers import ModelResult, OpenAICompatible
from reels_router.two_stage import extract_two_stage


@pytest.mark.anyio
async def test_mixed_slides_preserve_every_image_and_evidence(tmp_path):
    frames = []
    for slide, count in [(1, 1), (2, 10), (3, 1), (4, 10)]:
        for i in range(count):
            path = tmp_path / f'{slide}-{i}.jpg'
            path.write_bytes(b'jpeg')
            frame = {'id': f'visual-{slide}-{i}', 'slide_index': slide, 'path': path}
            if count > 1:
                frame.update(time_s=i * 0.5, rank=i + 1)
            frames.append(frame)
    transcript = {'slides': [
        {'slide_index': 2, 'segments': [{'text': 'Cafe A', 'start': 1.2, 'end': 2.4}]},
        {'slide_index': 4, 'text': 'Cafe B'},
    ]}
    sent = []
    class Visual:
        async def describe_many(self, prompt, group):
            sent.extend(frame['id'] for frame in group)
            return ModelResult(json.dumps({'frames': [
                {'id': f['id'], 'description': 'вид', 'visible_text': ['Cafe A']} for f in group
            ]}), 'model', 'test')
    class Text:
        async def generate(self, prompt):
            assert 'slide:2:speech:0' in prompt and 'slide:4:speech:0' in prompt
            return ModelResult(json.dumps({'places': [
                {'name': 'Cafe A', 'source_id': 'slide:2:speech:0', 'quote': 'Cafe A'},
                {'name': 'Cafe A', 'source_id': 'visual-4-9', 'quote': 'Cafe A'},
            ]}), 'model', 'test')
    metadata = {'id': 'post123'}
    result = await extract_two_stage(Visual(), Text(), metadata, transcript, frames, all_slides=True)
    assert sent == [f['id'] for f in frames]
    assert len(result['places']) == 1
    speech, image = result['places'][0]['evidence']
    assert (speech['slide_index'], speech['start_s'], speech['end_s']) == (2, 1.2, 2.4)
    assert (image['slide_index'], image['time_s'], image['rank']) == (4, 4.5, 10)
    assert speech['shortcode'] == image['shortcode'] == 'post123'
    sources = build_sources(metadata, transcript, result['places'], result['frame_readings'])
    data = build_input(result['places'], sources)
    item = {'place_ref': 'p0', 'type': 'recommend', 'action_scope': 'visit', 'action': 'Посетить',
            'condition': None, 'alternative_to': None, 'source_ids': ['slide:2:speech:0']}
    evidence = parse_advice(json.dumps({'items': [item]}), data)['items'][0]['evidence'][0]
    assert (evidence['slide_index'], evidence['start_s'], evidence['end_s']) == (2, 1.2, 2.4)
    assert evidence['shortcode'] == 'post123'


@pytest.mark.parametrize('items', [
    [(1, False), (1, False)], [(1, True)] * 11,
    [(1, False), (3, False)], [(1, True), (1, False)],
])
def test_invalid_slide_sequence_is_rejected(tmp_path, items):
    path = tmp_path / 'x.jpg'
    path.write_bytes(b'jpeg')
    frames = [{'id': str(i), 'path': path, 'slide_index': slide, **({'time_s': i} if video else {})}
              for i, (slide, video) in enumerate(items)]
    with pytest.raises(ValueError):
        validate_frames(frames, all_slides=True)


@pytest.mark.anyio
async def test_provider_labels_include_slide_and_time(tmp_path):
    path = tmp_path / 'x.jpg'
    path.write_bytes(b'\xff\xd8\xff')
    def handler(request):
        content = json.loads(request.content)['messages'][0]['content']
        assert any('slide_index=2' in c.get('text', '') and 'time_s=1.5' in c.get('text', '')
                   and 'rank=3' in c.get('text', '') for c in content)
        return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatible(client, 'https://example.test', 'unused', 'vision', 'test')
        await provider.describe_many('prompt', [{'id': 'f', 'path': path, 'slide_index': 2, 'time_s': 1.5, 'rank': 3}])
