import json

import pytest

from reels_router.author_advice import build_input, build_sources, extract_author_advice, parse_advice
from reels_router.providers import ModelResult


def item(ref='p0', alternative=None):
    return {'place_ref': ref, 'type': 'caution', 'action_scope': 'shopping',
            'action': 'Проверять цены', 'condition': None, 'alternative_to': alternative,
            'source_ids': ['speech:1']}


def test_evidence_is_copied_from_source_and_invalid_references_fail():
    data = build_input([{'name': 'Akihabara'}],
                       [{'id': 'speech:1', 'text': 'Проверяйте цены.', 'start_s': 2, 'end_s': 4}])
    result = parse_advice(json.dumps({'items': [item()]}), data)
    assert result['items'][0]['evidence'] == [{'source_id': 'speech:1', 'quote': 'Проверяйте цены.',
                                               'start_s': 2, 'end_s': 4}]
    bad = item()
    bad['source_ids'] = ['invented']
    with pytest.raises(ValueError):
        parse_advice(json.dumps({'items': [bad]}), data)


def test_mirrored_alternatives_are_rejected():
    data = build_input([{'name': 'A'}, {'name': 'B'}], [{'id': 'speech:1', 'text': 'B вместо A'}])
    with pytest.raises(ValueError):
        parse_advice(json.dumps({'items': [item('p0', 'p1'), item('p1', 'p0')]}), data)


@pytest.mark.anyio
async def test_empty_places_do_not_call_model():
    class Provider:
        async def generate(self, prompt):
            raise AssertionError('Запрос модели не нужен')
    result = await extract_author_advice(Provider(), [], [])
    assert result['status'] == 'no_places'


@pytest.mark.anyio
async def test_empty_success_is_not_an_error():
    class Provider:
        async def generate(self, prompt):
            return ModelResult('{"items": []}', 'model', 'provider', {'total_tokens': 10})
    result = await extract_author_advice(Provider(), [{'name': 'A'}], [{'id': 's', 'text': 'A'}])
    assert result['status'] == 'complete' and result['items'] == []
    assert result['usage']['total_tokens'] == 10


def test_sources_preserve_segments_and_visual_provenance():
    result = build_sources({'description': 'Подпись'},
                           {'text': 'Полный текст', 'segments': [{'text': 'Совет', 'start': 1, 'end': 2}]},
                           [{'evidence': [{'source_id': 'frame-1', 'visible_text': 'Вывеска', 'time_s': 3}]}])
    assert result == [{'id': 'caption:0', 'text': 'Подпись'},
                      {'id': 'speech:0', 'text': 'Совет', 'start_s': 1, 'end_s': 2},
                      {'id': 'visual:0', 'text': 'Вывеска', 'image_source_id': 'frame-1',
                       'verification': 'model_visual_claim', 'time_s': 3}]
