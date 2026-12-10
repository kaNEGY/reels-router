"""Добавляет фотопубликацию в локальный датасет с переиспользованием media worker."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from reels_router.carousel import prepare_carousel
from reels_router.schemas import CreateJob
from reels_router.settings import Settings


async def add_carousel(link, dataset_dir, settings):
    url = CreateJob(urls=[link]).urls[0]
    if "/p/" not in url:
        raise ValueError("Для этого датасета ожидается ссылка /p/")
    shortcode = url.rstrip("/").rsplit("/", 1)[-1]
    index = dataset_dir / "carousels.json"
    dataset = json.loads(index.read_text(encoding="utf-8")) if index.exists() else {
        "schema_version": 1, "carousels": [],
    }
    entry = next((item for item in dataset["carousels"] if item["shortcode"] == shortcode), None)
    if entry and entry["slides"] and all(
        (dataset_dir / slide[key]).is_file() for slide in entry["slides"] for key in ("path", "original_path")
    ):
        return entry

    directory = dataset_dir / "frames" / "carousels" / shortcode
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="carousel-", dir=directory) as folder_name:
        folder = Path(folder_name)
        originals = folder / "originals"
        originals.mkdir()
        files = await prepare_carousel(url, folder, settings, originals_dir=originals)
        metadata = json.loads(files["metadata"].read_text(encoding="utf-8"))
        manifest = json.loads(files["slides_manifest"].read_text(encoding="utf-8"))
        originals_by_stem = {path.stem: path for path in originals.iterdir()}
        (directory / "originals").mkdir(exist_ok=True)
        slides = []
        for slide in manifest["slides"]:
            file = folder / slide.pop("file")
            original = originals_by_stem[file.stem]
            output, original_output = directory / file.name, directory / "originals" / original.name
            os.replace(file, output)
            os.replace(original, original_output)
            slides.append({**slide, "path": output.relative_to(dataset_dir).as_posix(),
                           "original_path": original_output.relative_to(dataset_dir).as_posix()})
        if entry is None:
            entry = {"id": max((row["id"] for row in dataset["carousels"]), default=0) + 1,
                     "shortcode": shortcode, "url": url, "target_places": [], "review": {"status": "pending"}}
            dataset["carousels"].append(entry)
        entry.update(metadata=metadata, slides=slides)
        temporary_index = folder / index.name
        temporary_index.write_text(json.dumps(dataset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary_index, index)
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--dataset-dir", type=Path, default=Path("dataset"))
    args = parser.parse_args()
    entry = asyncio.run(add_carousel(args.url, args.dataset_dir, Settings()))
    print(f"{entry['shortcode']}: {len(entry['slides'])} слайдов в {args.dataset_dir / 'carousels.json'}")


if __name__ == "__main__":
    main()
