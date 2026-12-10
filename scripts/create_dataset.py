"""Собрать черновик датасета из сохранённых результатов исследования.

Запуск из корня репозитория: py scripts/create_dataset.py --transcribe
Без --transcribe используются только ранее сохранённые транскрипты.
Существующие записи не перезаписываются, чтобы сохранить ручную разметку.
"""

import argparse
import json
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = ROOT / "outputs"
DATASET = ROOT / "dataset" / "dataset.json"
MODEL = "whisper-large-v3-turbo"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def api_key():
    key = os.environ.get("GROQ_API_KEY")
    if key:
        return key
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            name, separator, value = line.partition("=")
            if separator and name.strip() == "GROQ_API_KEY":
                return value.strip().strip("\"'")
    raise ValueError("Для --transcribe нужен GROQ_API_KEY в окружении или в .env")


def transcribe(audio, key):
    if audio.stat().st_size > 25_000_000:
        raise ValueError("Аудиофайл превышает 25 MB")
    boundary = "dataset-" + uuid.uuid4().hex
    body = bytearray()
    for name, value in (("model", MODEL), ("response_format", "verbose_json")):
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.m4a"\r\nContent-Type: audio/mp4\r\n\r\n'.encode())
    body.extend(audio.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode())
    request = Request("https://api.groq.com/openai/v1/audio/transcriptions", data=body, headers={
        "Authorization": "Bearer " + key,
        "User-Agent": "reels-router-guide/0.1",
        "Content-Type": "multipart/form-data; boundary=" + boundary,
    })
    with urlopen(request, timeout=180) as response:
        return json.load(response)


def transcript_record(raw):
    text = raw.get("text", "")
    return {
        "status": "ok" if text.strip() else "no_speech",
        "provider": "groq", "model": MODEL,
        "language": raw.get("language"), "text": text,
        "segments": [{"start_s": s.get("start"), "end_s": s.get("end"), "text": s.get("text", "")}
                     for s in raw.get("segments", [])],
    }


def frame_sources(item):
    """Использовать сохранённые отобранные кадры, не запускать модель повторно."""
    special = ROOT.parent / "local-artifacts" / "gemma-top10-20261112" / "result"
    result = special / "results.json"
    if result.exists():
        ranking = read_json(result)
        if ranking.get("reel") == item["id"]:
            return [(special / f"{i:02d}.jpg", row["time_s"]) for i, row in enumerate(ranking["top"][:10], 1)], ranking
    folder = OUTPUTS / "dataset_rankings" / item["id"]
    if not (folder / "results.json").exists():
        folder = OUTPUTS / "multimodal_frames" / item["id"]
    result = folder / "results.json"
    if result.exists():
        ranking = read_json(result)
        return [(folder / row["frame"], row["time_s"]) for row in ranking.get("diverse", [])[:10] if (folder / row["frame"]).is_file()], ranking
    return [(Path(frame["path"]), frame["time_s"]) for frame in item.get("frames", [])], {}


def selected_frames(item, record_id, previous=()):
    frame_rows, ranking = frame_sources(item)
    if previous:
        if [f["time_s"] for f in previous] != [t for _, t in frame_rows[:len(previous)]]:
            raise ValueError(f"Изменился порядок ранее сохранённых кадров {item['id']}")
    frames = []
    for rank, (path, time_s) in enumerate(frame_rows, 1):
        if not path.is_file():
            raise FileNotFoundError(path)
        relative = Path("frames") / f"{record_id:06d}" / f"{rank:02d}.jpg"
        destination = DATASET.parent / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if destination.read_bytes() != path.read_bytes():
                raise ValueError(f"Содержимое {relative} отличается от источника")
        else:
            shutil.copyfile(path, destination)
        frame = dict(previous[rank - 1]) if rank <= len(previous) else {}
        frame.update(rank=rank, time_s=time_s, path=relative.as_posix())
        frames.append(frame)
    selection = {"model": ranking.get("model"), "revision": ranking.get("reference_revision", ranking.get("revision")),
                 "available_count": len(frames)}
    return frames, selection


def build_record(item, metadata, record_id, do_transcribe, key):
    shortcode = item["id"]
    source = metadata.get(shortcode, {})
    published = source.get("upload_date")
    if published:
        try:
            published = datetime.strptime(published, "%Y%m%d").date().isoformat()
        except ValueError:
            published = None
    raw_path = OUTPUTS / "dataset_asr" / f"{shortcode}.json"
    old_raw = OUTPUTS / "groq_api_guide" / shortcode / "asr_response.json"
    transcript = {"status": "not_run", "provider": None, "model": None, "language": None, "text": None, "segments": []}
    raw = None
    if raw_path.exists():
        raw = read_json(raw_path)
    elif old_raw.exists():
        raw = read_json(old_raw)
    elif do_transcribe:
        audio = OUTPUTS / "reels_augmentations" / shortcode / "audio.m4a"
        try:
            raw = transcribe(audio, key)
            write_json(raw_path, raw)
        except (OSError, ValueError, HTTPError, URLError) as error:
            transcript["status"] = "failed"
            detail = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
            print(f"ASR {shortcode}: ошибка {detail}")
    if raw is not None:
        transcript = transcript_record(raw)

    frames, selection = selected_frames(item, record_id)

    result_path = OUTPUTS / "multimodal_live" / f"{shortcode}.json"
    result = read_json(result_path) if result_path.exists() else {}
    return {
        "id": record_id, "shortcode": shortcode, "url": item["url"],
        "metadata": {"caption": source.get("description"), "duration_s": source.get("duration"),
                     "published_at": published, "platform_geotag": source.get("location")},
        "transcript": transcript, "frames": frames,
        "frame_selection": selection,
        "mentions": [], "target_places": [],
        "model_suggestions": {"provider": result.get("provider"), "model": result.get("model"),
                              "coverage": result.get("coverage"), "places": result.get("places", [])},
        "review": {"status": "draft", "annotator": None, "reviewer": None},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcribe", action="store_true", help="Распознать недостающие аудиозаписи через Groq")
    parser.add_argument("--refresh-frames", action="store_true", help="Дополнить кадры из сохранённых рейтингов")
    parser.add_argument("--import-pilot", action="store_true", help="Добавить прежние записи каталога с их источниками")
    args = parser.parse_args()
    key = api_key() if args.transcribe else None
    inputs = read_json(OUTPUTS / "multimodal_live" / "inputs.json")
    metadata = read_json(OUTPUTS / "reels_augmentations" / "media_manifest.json")
    dataset = read_json(DATASET) if DATASET.exists() else {"schema_version": "1.0", "reels": []}
    existing = {row["shortcode"]: row for row in dataset["reels"]}
    next_id = max((row["id"] for row in dataset["reels"]), default=0) + 1
    for item in inputs:
        if item["id"] in existing:
            row = existing[item["id"]]
            if args.refresh_frames:
                row["frames"], row["frame_selection"] = selected_frames(item, row["id"], row["frames"])
                write_json(DATASET, dataset)
            if args.transcribe and row["transcript"]["status"] in {"not_run", "failed"}:
                shortcode = item["id"]
                cache = OUTPUTS / "dataset_asr" / f"{shortcode}.json"
                audio = OUTPUTS / "reels_augmentations" / shortcode / "audio.m4a"
                try:
                    raw = read_json(cache) if cache.exists() else transcribe(audio, key)
                    if not cache.exists():
                        write_json(cache, raw)
                    row["transcript"] = transcript_record(raw)
                    write_json(DATASET, dataset)
                    print(f"ASR {shortcode}: {row['transcript']['status']}")
                except (OSError, ValueError, HTTPError, URLError) as error:
                    detail = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
                    print(f"ASR {shortcode}: ошибка {detail}")
            print(f"SKIP {item['id']}: запись уже существует")
            continue
        record = build_record(item, metadata, next_id, args.transcribe, key)
        dataset["reels"].append(record)
        write_json(DATASET, dataset)
        existing[item["id"]] = record
        next_id += 1
        print(f"OK {item['id']}: кадров {len(record['frames'])}, ASR {record['transcript']['status']}")
    if args.import_pilot:
        import_pilot(dataset)
        write_json(DATASET, dataset)


def import_pilot(dataset):
    catalog = read_json(ROOT / "research/fixtures/reels_places_catalog.json")
    report = read_json(OUTPUTS / "reels_route_pilot/takayama_report.json")
    points = {p["id"]: p for p in report["selected"] if p.get("origin") == "reel"}
    sources = {s["id"]: s for s in catalog["sources"]}
    for reel in dataset["reels"]:
        known = {m["id"] for m in reel["mentions"]}
        for place in catalog["places"]:
            mention_id = "pilot:" + place["id"]
            if mention_id in known or place["origin"] != "reel":
                continue
            refs = []
            for ref in place["evidence"]:
                source = sources[ref["source_id"]]
                if source["reel_url"] != reel["url"]:
                    continue
                kind = source["kind"]
                evidence = {"source": kind, "quote": ref["quote"], "source_id": source["id"]}
                if kind in {"caption", "transcript"}:
                    text = reel["metadata"]["caption"] if kind == "caption" else reel["transcript"]["text"]
                    if not text or ref["quote"] not in text:
                        raise ValueError(f"Цитата {mention_id} отсутствует в {source['id']}")
                else:
                    evidence.update(time_s=source["timestamp_s"], artifact=source["artifact"])
                refs.append(evidence)
            if not refs:
                continue
            mention = {"id": mention_id, "name": place["name"], "kind": place["kind"],
                       "description": place["description"], "evidence": refs,
                       "author_tips": place["author_tips"], "status": place["location_status"],
                       "origin": "research/fixtures/reels_places_catalog.json"}
            if place["location_status"] == "candidate_reviewed_in_pilot":
                point = points[place["route_node_id"]]
                if place["coordinates"] != {"lat": point["lat"], "lon": point["lon"]}:
                    raise ValueError(f"Координаты пилота расходятся для {mention_id}")
                mention["map_candidate"] = {"name": point["name"], "address": point["address"],
                                            **place["coordinates"], "provider": "Geoapify",
                                            "place_id": point["place_id"], "source": point["source"],
                                            "queried_at": point["details_queried_at"]}
            reel["mentions"].append(mention)
            known.add(mention_id)


if __name__ == "__main__":
    main()
