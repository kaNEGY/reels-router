"""Подготовка фото- и видеослайдов к мультимодальному извлечению."""

import asyncio
import json
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from instaloader import Instaloader, Post
from PIL import Image, ImageOps


def _read_post(shortcode):
    loader = Instaloader(quiet=True, max_connection_attempts=1, request_timeout=15)
    post = Post.from_shortcode(loader.context, shortcode)
    if post.typename not in {"GraphSidecar", "GraphImage"}:
        raise ValueError("По ссылке /p/ ожидается публикация с фотографиями")
    if post.typename == "GraphSidecar":
        slides = list(post.get_sidecar_nodes())
        urls = [(slide.video_url, "video") if slide.is_video else slide.display_url for slide in slides]
    else:
        urls = [post.url]
    if not urls or len(urls) != post.mediacount:
        raise ValueError("Получен неполный список слайдов")
    metadata = {
        "id": shortcode, "media_type": "carousel", "description": post.caption,
        "uploader": post.owner_username, "upload_date": post.date_utc.date().isoformat(),
        "hashtags": post.caption_hashtags, "slide_count": len(urls),
    }
    return metadata, urls


async def _download_image(client, url, max_bytes):
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.netloc != host
            or not host.endswith((".cdninstagram.com", ".fbcdn.net"))):
        raise ValueError("Неизвестный CDN для медиа Instagram")
    data = bytearray()
    async with client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes(chunk_size=65536):
            if len(data) + len(chunk) > max_bytes:
                raise ValueError("Слайды превышают общий лимит размера")
            data.extend(chunk)
    return data


def _save_slide(data, path, max_side, originals_dir):
    with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as original:
        if original.width * original.height > 25_000_000:
            raise ValueError("Слишком большое разрешение фотографии")
        if originals_dir is not None:
            extension = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[original.format]
            (originals_dir / f"{path.stem}.{extension}").write_bytes(data)
        image = ImageOps.exif_transpose(original).convert("RGB")
        original_size = image.size
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        image.save(path, format="JPEG", quality=92)
        return {"original_size": original_size, "size": image.size}


async def prepare_carousel(url, folder, settings, *, originals_dir=None):
    from .media import prepare_video_file

    folder = Path(folder)
    shortcode = urlsplit(url).path.strip("/").split("/")[-1]
    files = {"metadata": folder / "metadata.json", "slides_manifest": folder / "slides.json"}
    slides = []
    remaining = settings.max_download_bytes
    async with asyncio.timeout(settings.stage_timeout_seconds), httpx.AsyncClient(timeout=20) as client:
        metadata, urls = await asyncio.to_thread(_read_post, shortcode)
        for index, source in enumerate(urls, 1):
            is_video = isinstance(source, tuple)
            data = await _download_image(client, source[0] if is_video else source, remaining)
            remaining -= len(data)
            if is_video:
                slide_dir = folder / f"slide-{index:02}"
                slide_dir.mkdir()
                video = slide_dir / f"slide-{index:02}.mp4"
                await asyncio.to_thread(video.write_bytes, data)
                duration, prepared = await prepare_video_file(video, slide_dir, settings)
                files[f"slide_video_{index}"] = video
                if "audio" in prepared:
                    audio = folder / f"slide-{index:02}.flac"
                    prepared["audio"].rename(audio)
                    files[f"slide_audio_{index}"] = audio
                slides.append({"slide_index": index, "media_type": "video", "duration_s": duration,
                               "has_audio": "audio" in prepared})
                continue
            path = folder / f"{index:02}.jpg"
            sizes = await asyncio.to_thread(_save_slide, data, path, settings.carousel_max_side, originals_dir)
            files[f"slide_{index:02}"] = path
            slides.append({"slide_index": index, "file": path.name, **sizes})
    files["metadata"].write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    files["slides_manifest"].write_text(json.dumps({"slides": slides}), encoding="utf-8")
    return files
