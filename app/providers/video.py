from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import httpx

from app.config import ProviderSpec, resolve_binary, subprocess_kwargs
from app.providers.base import ProviderError, VideoResult, classify_http_error


def _image_to_data_uri(image_path: Path) -> str:
    ext = image_path.suffix.lower().lstrip(".") or "png"
    mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
    b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


async def _download_video(url: str, out_path: Path, timeout_sec: int = 120) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=True) as client:
        resp = await client.get(url)
        if resp.status_code >= 400:
            raise ProviderError(f"下载视频失败 (HTTP {resp.status_code}): {url}")
        out_path.write_bytes(resp.content)


class ArkSeedanceVideoProvider:
    """Volcengine Ark Seedance image-to-video async task adapter."""

    def __init__(self, spec: ProviderSpec, poll_timeout: int = 300, poll_interval: int = 4) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = False
        self.poll_timeout = poll_timeout
        self.poll_interval = poll_interval

    @property
    def is_configured(self) -> bool:
        return self.spec.is_configured

    async def generate_video(
        self,
        *,
        image_path: Path,
        motion_prompt: str,
        duration_sec: float,
        aspect_ratio: str,
        out_path: Path,
        variant: int = 0,
    ) -> VideoResult:
        dur = 5 if duration_sec <= 6 else 10
        prompt_text = f"{motion_prompt} --ratio {aspect_ratio} --duration {dur}"
        payload = {
            "model": self.model,
            "content": [
                {"type": "text", "text": prompt_text},
                {"type": "image_url", "image_url": {"url": _image_to_data_uri(image_path)}},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.spec.api_key}",
            "Content-Type": "application/json",
        }
        create_url = f"{self.spec.base_url}/contents/generations/tasks"
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(create_url, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise classify_http_error(self.name, resp.status_code, resp.text)
            task_id = resp.json().get("id")
            if not task_id:
                raise ProviderError(f"[{self.name}] 未返回任务 ID", provider_name=self.name)

            poll_url = f"{create_url}/{task_id}"
            max_polls = max(1, self.poll_timeout // max(1, self.poll_interval))
            for _ in range(max_polls):
                await asyncio.sleep(self.poll_interval)
                pr = await client.get(poll_url, headers=headers)
                if pr.status_code >= 400:
                    raise classify_http_error(self.name, pr.status_code, pr.text)
                body = pr.json()
                status = str(body.get("status", "")).lower()
                if status in ("succeeded", "completed"):
                    video_url = (body.get("content") or {}).get("video_url")
                    if not video_url:
                        raise ProviderError(f"[{self.name}] 任务完成但缺少 video_url", provider_name=self.name)
                    await _download_video(video_url, out_path)
                    return VideoResult(
                        file_path=out_path,
                        provider_name=self.name,
                        model_name=self.model,
                        motion_prompt=motion_prompt,
                        duration_sec=float(dur),
                        meta={"task_id": task_id, "variant": variant},
                    )
                if status in ("failed", "canceled", "expired"):
                    raise ProviderError(
                        f"[{self.name}] 视频任务失败: {body.get('error') or status}",
                        provider_name=self.name,
                    )

        raise ProviderError(f"[{self.name}] 视频任务轮询超时", provider_name=self.name)


class KlingVideoProvider:
    """Kling image-to-video async task adapter."""

    def __init__(self, spec: ProviderSpec, poll_timeout: int = 300, poll_interval: int = 4) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = False
        self.poll_timeout = poll_timeout
        self.poll_interval = poll_interval

    @property
    def is_configured(self) -> bool:
        return self.spec.is_configured

    async def generate_video(
        self,
        *,
        image_path: Path,
        motion_prompt: str,
        duration_sec: float,
        aspect_ratio: str,
        out_path: Path,
        variant: int = 0,
    ) -> VideoResult:
        dur = "5" if duration_sec <= 6 else "10"
        b64_img = base64.b64encode(image_path.read_bytes()).decode("ascii")
        payload = {
            "model_name": self.model,
            "image": b64_img,
            "prompt": motion_prompt,
            "duration": dur,
            "mode": "std",
        }
        headers = {
            "Authorization": f"Bearer {self.spec.api_key}",
            "Content-Type": "application/json",
        }
        create_url = f"{self.spec.base_url}/videos/image2video"
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(create_url, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise classify_http_error(self.name, resp.status_code, resp.text)
            task_id = (resp.json().get("data") or {}).get("task_id")
            if not task_id:
                raise ProviderError(f"[{self.name}] 未返回 task_id", provider_name=self.name)

            poll_url = f"{create_url}/{task_id}"
            max_polls = max(1, self.poll_timeout // max(1, self.poll_interval))
            for _ in range(max_polls):
                await asyncio.sleep(self.poll_interval)
                pr = await client.get(poll_url, headers=headers)
                if pr.status_code >= 400:
                    raise classify_http_error(self.name, pr.status_code, pr.text)
                data = pr.json().get("data") or {}
                status = str(data.get("task_status", "")).lower()
                if status == "succeed":
                    videos = (data.get("task_result") or {}).get("videos") or []
                    if not videos or not videos[0].get("url"):
                        raise ProviderError(f"[{self.name}] 缺少视频下载 URL", provider_name=self.name)
                    await _download_video(videos[0]["url"], out_path)
                    return VideoResult(
                        file_path=out_path,
                        provider_name=self.name,
                        model_name=self.model,
                        motion_prompt=motion_prompt,
                        duration_sec=float(dur),
                        meta={"task_id": task_id, "variant": variant},
                    )
                if status == "failed":
                    raise ProviderError(
                        f"[{self.name}] 视频任务失败: {data.get('task_status_msg', status)}",
                        provider_name=self.name,
                    )

        raise ProviderError(f"[{self.name}] 视频任务轮询超时", provider_name=self.name)


class GenericAsyncVideoProvider:
    """Fal.ai queue-style async image-to-video adapter."""

    def __init__(self, spec: ProviderSpec, poll_timeout: int = 300, poll_interval: int = 4) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = False
        self.poll_timeout = poll_timeout
        self.poll_interval = poll_interval

    @property
    def is_configured(self) -> bool:
        return self.spec.is_configured

    async def generate_video(
        self,
        *,
        image_path: Path,
        motion_prompt: str,
        duration_sec: float,
        aspect_ratio: str,
        out_path: Path,
        variant: int = 0,
    ) -> VideoResult:
        headers = {
            "Authorization": f"Key {self.spec.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "prompt": motion_prompt,
            "image_url": _image_to_data_uri(image_path),
            "duration": "5" if duration_sec <= 6 else "10",
            "aspect_ratio": aspect_ratio,
        }
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(self.spec.endpoint, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise classify_http_error(self.name, resp.status_code, resp.text)
            submit = resp.json()
            status_url = submit.get("status_url")
            response_url = submit.get("response_url")
            if not status_url or not response_url:
                raise ProviderError(f"[{self.name}] 未返回轮询 URL", provider_name=self.name)

            max_polls = max(1, self.poll_timeout // max(1, self.poll_interval))
            for _ in range(max_polls):
                await asyncio.sleep(self.poll_interval)
                sr = await client.get(status_url, headers=headers)
                if sr.status_code >= 400:
                    raise classify_http_error(self.name, sr.status_code, sr.text)
                status = str(sr.json().get("status", "")).upper()
                if status == "COMPLETED":
                    rr = await client.get(response_url, headers=headers)
                    if rr.status_code >= 400:
                        raise classify_http_error(self.name, rr.status_code, rr.text)
                    v_url = (rr.json().get("video") or {}).get("url")
                    if not v_url:
                        raise ProviderError(f"[{self.name}] 缺少 video.url", provider_name=self.name)
                    await _download_video(v_url, out_path)
                    return VideoResult(
                        file_path=out_path,
                        provider_name=self.name,
                        model_name=self.model,
                        motion_prompt=motion_prompt,
                        duration_sec=5.0 if duration_sec <= 6 else 10.0,
                        meta={"variant": variant},
                    )
                if status in ("FAILED", "CANCELED"):
                    raise ProviderError(f"[{self.name}] 任务失败: {status}", provider_name=self.name)

        raise ProviderError(f"[{self.name}] 轮询超时", provider_name=self.name)


class MockVideoProvider:
    """Real FFmpeg zoompan camera-motion generator turning an approved keyframe into an H.264 MP4 clip."""

    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = True

    @property
    def is_configured(self) -> bool:
        return self.spec.enabled

    async def generate_video(
        self,
        *,
        image_path: Path,
        motion_prompt: str,
        duration_sec: float,
        aspect_ratio: str,
        out_path: Path,
        variant: int = 0,
    ) -> VideoResult:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        w, h = (720, 1280) if aspect_ratio == "9:16" else (1280, 720)
        fps = 24
        dur = max(2.0, min(6.0, float(duration_sec)))
        frames = max(24, int(round(dur * fps)))

        mp = motion_prompt.lower()
        if variant == 1:
            # Alternate motion direction in race A/B mode so candidates look visibly distinct
            if "zoom_out" in mp or "zoom out" in mp:
                mode = "pan_left"
            else:
                mode = "zoom_out"
        elif "pan_right" in mp or "pan right" in mp:
            mode = "pan_right"
        elif "pan_left" in mp or "pan left" in mp:
            mode = "pan_left"
        elif "zoom_out" in mp or "zoom out" in mp:
            mode = "zoom_out"
        else:
            mode = "zoom_in"

        if mode == "zoom_in":
            zp = f"zoompan=z='min(zoom+0.0018,1.18)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"
        elif mode == "zoom_out":
            zp = f"zoompan=z='if(eq(on,1),1.18,max(1.0,zoom-0.0018))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"
        elif mode == "pan_right":
            zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(on/{max(1, frames - 1)})':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"
        else:
            zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(1-on/{max(1, frames - 1)})':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps}"

        cmd = [
            resolve_binary("ffmpeg"),
            "-y",
            "-loop",
            "1",
            "-i",
            str(image_path),
            "-vf",
            f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2},{zp},format=yuv420p",
            "-t",
            f"{dur:.2f}",
            "-r",
            str(fps),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **subprocess_kwargs(),
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="ignore")[-400:]
            raise ProviderError(f"[{self.name}] FFmpeg zoompan 失败: {err}", provider_name=self.name)

        return VideoResult(
            file_path=out_path,
            provider_name=self.name,
            model_name=self.model,
            motion_prompt=motion_prompt,
            duration_sec=dur,
            meta={"motion_mode": mode, "variant": variant, "variant_label": "A" if variant == 0 else "B"},
        )


def build_video_adapter(spec: ProviderSpec, poll_timeout: int = 300, poll_interval: int = 4) -> Any:
    if spec.kind == "mock":
        return MockVideoProvider(spec)
    if spec.kind == "ark_seedance":
        return ArkSeedanceVideoProvider(spec, poll_timeout=poll_timeout, poll_interval=poll_interval)
    if spec.kind == "kling":
        return KlingVideoProvider(spec, poll_timeout=poll_timeout, poll_interval=poll_interval)
    return GenericAsyncVideoProvider(spec, poll_timeout=poll_timeout, poll_interval=poll_interval)
