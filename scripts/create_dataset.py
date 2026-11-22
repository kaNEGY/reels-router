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
    folder = OUTPUTS / "multimodal_frames" / item["id"]
    result = folder / "results.json"
    if result.exists():
        ranking = read_json(result)
        return [(folder / row["frame"], row["time_s"]) for row in ranking.get("diverse", [])[:10] if (folder / row["frame"]).is_file()], ranking
    return [(Path(frame["path"]), frame["time_s"]) for frame in item.get("frames", [])], {}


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

    frame_rows, ranking = frame_sources(item)
    frames = []
    for path, time_s in frame_rows:
        if not path.is_file():
            continue
        rank = len(frames) + 1
        relative = Path("frames") / f"{record_id:06d}" / f"{rank:02d}.jpg"
        destination = DATASET.parent / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        frames.append({"rank": rank, "time_s": time_s, "path": relative.as_posix()})

    result_path = OUTPUTS / "multimodal_live" / f"{shortcode}.json"
    result = read_json(result_path) if result_path.exists() else {}
    return {
        "id": record_id, "shortcode": shortcode, "url": item["url"],
        "metadata": {"caption": source.get("description"), "duration_s": source.get("duration"),
                     "published_at": published, "platform_geotag": source.get("location")},
        "transcript": transcript, "frames": frames,
        "frame_selection": {"model": ranking.get("model"), "revision": ranking.get("reference_revision", ranking.get("revision")),
                            "available_count": len(frames)},
        "mentions": [], "target_places": [],
        "model_suggestions": {"provider": result.get("provider"), "model": result.get("model"),
                              "coverage": result.get("coverage"), "places": result.get("places", [])},
        "review": {"status": "draft", "annotator": None, "reviewer": None},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcribe", action="store_true", help="Распознать недостающие аудиозаписи через Groq")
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


if __name__ == "__main__":
    main()
