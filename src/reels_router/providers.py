"""Контракты API-моделей и адаптер для OpenAI-совместимого протокола."""

import asyncio
import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx


@dataclass(frozen=True)
class ModelResult:
    text: str
    model: str
    provider: str
    usage: dict | None = None
    segments: list | None = None


class ASRProvider(Protocol):
    async def transcribe(self, audio: Path) -> ModelResult: ...


class TextProvider(Protocol):
    async def generate(self, prompt: str) -> ModelResult: ...


class VisionProvider(Protocol):
    async def describe(self, prompt: str, image: Path) -> ModelResult: ...

    async def describe_many(self, prompt: str, frames: list[dict]) -> ModelResult: ...


class ProviderError(Exception):
    """Ошибка без тела ответа и URL: они могут содержать чувствительные данные."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class ProviderOutputLimit(ProviderError):
    """Модель остановилась до завершения структурированного ответа."""


class ProviderDailyQuota(ProviderError):
    """Дневная квота исчерпана; немедленные повторы не помогут."""


class OpenAICompatible:
    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str, model: str, provider: str, chat_options=None, *, expected_model=None, retry_429=True, retry_transient=False, visual_defaults=True, split_visual_on_error=True):
        if not all((base_url, api_key, model, provider)):
            raise ValueError("Не заданы настройки провайдера")
        self.client, self.base_url, self.model, self.provider = client, base_url.rstrip("/"), model, provider
        self.chat_options = chat_options or {}
        self.expected_model = expected_model
        self.retry_429 = retry_429
        self.retry_transient = retry_transient
        self.visual_defaults = visual_defaults
        self.split_visual_on_error = split_visual_on_error
        self.headers = {"Authorization": f"Bearer {api_key}", "User-Agent": "reels-router/0.1"}

    async def _post(self, path, **kwargs):
        transient_retried = False
        try:
            for attempt in range(4):
                try:
                    response = await self.client.post(self.base_url + path, headers=self.headers, **kwargs)
                except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError):
                    if not self.retry_transient or transient_retried or attempt == 3:
                        raise
                    transient_retried = True
                    await asyncio.sleep(2)
                    continue
                if (self.retry_transient and not transient_retried and attempt < 3
                        and response.status_code in {408, 500, 502, 503, 504}):
                    transient_retried = True
                    await asyncio.sleep(2)
                    continue
                if response.status_code != 429 or attempt == 3 or not self.retry_429:
                    break
                # Ошибка размера не лечится ожиданием: вызывающий уменьшит бюджет.
                try:
                    message = str(response.json().get('error', {}).get('message', ''))
                except ValueError:
                    message = ''
                if 'per day' in message.lower():
                    raise ProviderDailyQuota('Дневная квота провайдера исчерпана', 429)
                if 'request too large' in message.lower():
                    raise ProviderError('Превышен бюджет токенов запроса', 413)
                try:
                    delay = float(response.headers.get('retry-after', '30'))
                except ValueError:
                    delay = 30
                await asyncio.sleep(max(1, min(delay, 60)))
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Ожидался JSON-объект")
            return payload
        except httpx.HTTPStatusError as exc:
            raise ProviderError(f"Провайдер вернул HTTP {exc.response.status_code}", exc.response.status_code) from None
        except (httpx.RequestError, ValueError):
            raise ProviderError("Провайдер недоступен или вернул некорректный JSON") from None

    async def transcribe(self, audio: Path) -> ModelResult:
        content = await asyncio.to_thread(audio.read_bytes)
        data = await self._post("/audio/transcriptions", data={"model": self.model, "response_format": "json"},
                                files={"file": (audio.name, content, "audio/flac")})
        if not isinstance(data.get("text"), str):
            raise ProviderError("В ответе ASR нет текста")
        return ModelResult(data["text"], self.model, self.provider, data.get("usage"), data.get("segments"))

    async def _chat(self, content, **options) -> ModelResult:
        data = await self._post("/chat/completions", json={"model": self.model,
                                "messages": [{"role": "user", "content": content}], **self.chat_options, **options})
        if self.expected_model is not None and data.get("model") != self.expected_model:
            raise ProviderError("Провайдер вернул неожиданную модель")
        try:
            if data['choices'][0].get('finish_reason') == 'length':
                raise ProviderOutputLimit('Ответ модели обрезан по лимиту токенов')
            text = data["choices"][0]["message"]["content"]
            if not isinstance(text, str):
                raise TypeError
        except (KeyError, IndexError, TypeError):
            raise ProviderError("В ответе модели нет текста") from None
        return ModelResult(text, data["model"] if self.expected_model is not None else self.model, self.provider, data.get("usage"))

    async def generate(self, prompt: str) -> ModelResult:
        return await self._chat(prompt)

    async def describe(self, prompt: str, image: Path) -> ModelResult:
        encoded = base64.b64encode(await asyncio.to_thread(image.read_bytes)).decode("ascii")
        return await self._chat([{"type": "text", "text": prompt},
                                 {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}}])

    async def describe_many(self, prompt: str, frames: list[dict]) -> ModelResult:
        if len(frames) > 6:
            raise ValueError('Максимум шесть кадров в запросе')
        content = [{"type": "text", "text": prompt}]
        size = len(prompt.encode('utf-8'))
        for frame in frames:
            raw = await asyncio.to_thread(frame['path'].read_bytes)
            size += len(raw) * 4 // 3
            if size > 18_000_000:
                raise ValueError('Изображения превышают бюджет запроса')
            if not raw.startswith(b'\xff\xd8\xff'):
                raise ValueError('Ожидается JPEG от frame worker')
            encoded = base64.b64encode(raw).decode('ascii')
            label = (f"Slide source_id={frame['id']}; slide_index={frame['slide_index']}"
                     if "slide_index" in frame else f"Frame source_id={frame['id']}; time_s={frame['time_s']}")
            if 'slide_index' in frame and 'time_s' in frame:
                label += f"; time_s={frame['time_s']}"
            if 'rank' in frame:
                label += f"; rank={frame['rank']}"
            content += [{"type": "text", "text": label},
                        {"type": "image_url", "image_url": {"url": 'data:image/jpeg;base64,' + encoded}}]
        options = ({'max_completion_tokens': 4000, 'response_format': {'type': 'json_object'},
                    'temperature': 0.1} if self.visual_defaults else {})
        options.update(self.chat_options)
        return await self._chat(content, **options)
