import argparse
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

parser = argparse.ArgumentParser()
parser.add_argument('--download', action='store_true')
parser.add_argument('--base-url', default='https://routing.openstreetmap.de/routed-foot')
parser.add_argument('--data-dir', type=Path, default=Path(__file__).resolve().parent)
parser.add_argument('--log', type=Path, default=Path('data/raw/tokyo-routing/requests.jsonl'))
args = parser.parse_args()
pois_path = args.data_dir / 'pois.json'
pois = json.loads(pois_path.read_text())
provenance_path = args.data_dir / 'provenance.json'
provenance = json.loads(provenance_path.read_text())
assert hashlib.sha256(pois_path.read_bytes()).hexdigest() == provenance['pois_sha256']
assert [p['id'] for p in pois] == provenance['poi_order']
path = args.data_dir / 'walking_matrix.json'
downloaded = False
if not path.exists():
    if not args.download:
        raise SystemExit('Matrix missing. Restore the committed snapshot or explicitly pass --download.')
    coordinates = ';'.join(f"{p['lon']:.7f},{p['lat']:.7f}" for p in pois)
    url = args.base_url.rstrip('/') + '/table/v1/foot/' + coordinates + '?' + urlencode({
        'annotations': 'duration', 'generate_hints': 'false'})
    args.log.parent.mkdir(parents=True, exist_ok=True)
    with args.log.open('a') as log:
        log.write(json.dumps({'started_at': datetime.now(timezone.utc).isoformat(), 'url': url}) + '\n')
        log.flush()
        subprocess.run(['curl', '-sSL', '--fail', '--max-time', '60', '-A',
                        'ReelsRouterResearch/0.1 (https://github.com/kaNEGY/reels-router)',
                        url, '-o', str(path) + '.part'], check=True, stderr=log)
    response = json.loads(Path(str(path) + '.part').read_text())
    assert response['code'] == 'Ok'
    assert len(response['durations']) == len(pois)
    assert all(len(row) == len(pois) for row in response['durations'])
    Path(str(path) + '.part').rename(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    provenance.update(dataset_version=f'tokyo-routing-{datetime.now(timezone.utc).date()}-{digest[:8]}',
                      retrieved_at_utc=datetime.now(timezone.utc).isoformat(),
                      matrix_request_url=url, matrix_data_version=response.get('data_version'),
                      matrix_sha256=digest)
    downloaded = True
    provenance_path.write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + '\n')
assert hashlib.sha256(path.read_bytes()).hexdigest() == provenance['matrix_sha256']
response = json.loads(path.read_text())
assert response['code'] == 'Ok'
assert len(response['durations']) == len(pois)
assert all(len(row) == len(pois) for row in response['durations'])
print(f'{len(pois)} points, {len(pois)}x{len(pois)} matrix: ' +
      ('downloaded a new snapshot' if downloaded else 'verified cached snapshot; no network request'))
