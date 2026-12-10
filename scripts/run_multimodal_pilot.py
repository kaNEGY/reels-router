"""Локальный запуск того же extractor, что используется Kafka worker.

Вход — JSON-массив id/url/sources/frames (JPEG path/id/time_s).
Ключ берётся из указанной переменной окружения либо .env, не из аргумента CLI.
"""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
from time import perf_counter

import httpx

from reels_router.multimodal import PROMPT, extract_multimodal
from reels_router.providers import OpenAICompatible


def read_key(name, env_file):
    if os.getenv(name):
        return os.environ[name]
    if env_file.is_file():
        for line in env_file.read_text(encoding='utf-8-sig').splitlines():
            key, sep, value = line.partition('=')
            if sep and key.strip() == name:
                return value.strip().strip('\"\'')
    raise ValueError(f'Не задан {name}')


async def run(args):
    inputs = json.loads(args.inputs.read_text(encoding='utf-8'))
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    async with httpx.AsyncClient(timeout=120) as client:
        options = {'max_completion_tokens': args.max_output_tokens}
        if args.reasoning_effort:
            options['reasoning_effort'] = args.reasoning_effort
        provider = OpenAICompatible(client, args.base_url, read_key(args.key_env, args.env_file), args.model, args.provider, options)
        for item in inputs:
            if args.only and item['id'] not in args.only:
                continue
            if not all(c.isalnum() or c in '-_' for c in item['id']):
                raise ValueError('Некорректный reel ID')
            frames = [{**f, 'path': Path(f['path'])} for f in item['frames'][:args.top_n]]
            identity = {'sources': item['sources'], 'frames': [{**f, 'path': None,
                         'sha256': hashlib.sha256(f['path'].read_bytes()).hexdigest()} for f in frames],
                        'prompt': PROMPT, 'model': args.model, 'provider': args.provider, 'base_url': args.base_url,
                        'options': options}
            fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            path = args.output / (item['id'] + '.json')
            cached = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
            if cached.get('fingerprint') == fingerprint and not args.refresh:
                results.append(cached)
                print('CACHE', item['id'], flush=True)
                continue
            print('REQUEST', item['id'], 'images', len(frames), flush=True)
            started = perf_counter()
            try:
                result = await extract_multimodal(provider, item['sources'], frames, args.top_n)
            except Exception as error:
                result = {'status': 'failed', 'error_type': type(error).__name__,
                          'http_status': getattr(error, 'status_code', None)}
            result.update(reel_id=item['id'], reel_url=item['url'], elapsed_s=perf_counter()-started)
            if result.get('status') != 'failed':
                result['fingerprint'] = fingerprint
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            results.append(result)
            print('RESULT', item['id'], result.get('visual_status', result.get('status')),
                  'places', len(result.get('places', [])), 'seconds', round(result['elapsed_s'], 1), flush=True)
    (args.output/'batch.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--key-env', default='GROQ_API_KEY')
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--provider', required=True)
    parser.add_argument('--top-n', type=int, default=3, choices=(1, 2, 3))
    parser.add_argument('--only', nargs='*')
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--max-output-tokens', type=int, default=4000)
    parser.add_argument('--reasoning-effort', default='')
    asyncio.run(run(parser.parse_args()))
