from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import textwrap
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

from app.config import ProviderSpec
from app.providers.base import ImageResult, ProviderError, classify_http_error


def _aspect_to_size(aspect_ratio: str) -> tuple[int, int]:
    return (720, 1280) if aspect_ratio == "9:16" else (1280, 720)


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for path in candidates:
        p = Path(path)
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


async def _download_to_file(url: str, out_path: Path, timeout_sec: int = 90) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=True) as client:
        resp = await client.get(url)
        if resp.status_code >= 400:
            raise ProviderError(f"下载图片失败 (HTTP {resp.status_code}): {url}")
        out_path.write_bytes(resp.content)


class OpenAICompatibleImageProvider:
    """Supports OpenAI gpt-image-1 and Volcengine Ark Seedream /images/generations."""

    def __init__(self, spec: ProviderSpec, timeout_sec: int = 90) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = False
        self.timeout_sec = timeout_sec

    @property
    def is_configured(self) -> bool:
        return self.spec.is_configured

    async def generate_image(
        self,
        *,
        prompt: str,
        shot_seq: int,
        shot_title: str,
        aspect_ratio: str,
        style_preset: str,
        out_path: Path,
        variant: int = 0,
    ) -> ImageResult:
        width, height = _aspect_to_size(aspect_ratio)
        size_str = "1024x1792" if aspect_ratio == "9:16" else "1792x1024"
        if "seedream" in self.model.lower():
            size_str = "720x1280" if aspect_ratio == "9:16" else "1280x720"
        payload: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "size": size_str,
            "n": 1,
        }
        headers = {
            "Authorization": f"Bearer {self.spec.api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self.spec.base_url}/images/generations"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError(f"[{self.name}] 网络错误: {exc}", provider_name=self.name) from exc

        if resp.status_code >= 400:
            raise classify_http_error(self.name, resp.status_code, resp.text)

        data = resp.json()
        try:
            item = data["data"][0]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if item.get("b64_json"):
                out_path.write_bytes(base64.b64decode(item["b64_json"]))
            elif item.get("url"):
                await _download_to_file(item["url"], out_path, timeout_sec=self.timeout_sec)
            else:
                raise KeyError("missing b64_json and url")
        except (KeyError, IndexError, ValueError) as exc:
            raise ProviderError(f"[{self.name}] 解析图片响应失败: {exc}", provider_name=self.name) from exc

        return ImageResult(
            file_path=out_path,
            provider_name=self.name,
            model_name=self.model,
            prompt_used=prompt,
            width=width,
            height=height,
            meta={"variant": variant},
        )


class DashScopeImageProvider:
    """Alibaba Wanx async submit + poll image generator."""

    def __init__(self, spec: ProviderSpec, timeout_sec: int = 120) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = False
        self.timeout_sec = timeout_sec

    @property
    def is_configured(self) -> bool:
        return self.spec.is_configured

    async def generate_image(
        self,
        *,
        prompt: str,
        shot_seq: int,
        shot_title: str,
        aspect_ratio: str,
        style_preset: str,
        out_path: Path,
        variant: int = 0,
    ) -> ImageResult:
        width, height = _aspect_to_size(aspect_ratio)
        size = "720*1280" if aspect_ratio == "9:16" else "1280*720"
        headers = {
            "Authorization": f"Bearer {self.spec.api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
        }
        submit_url = f"{self.spec.base_url}/services/aigc/text2image/image-synthesis"
        payload = {
            "model": self.model,
            "input": {"prompt": prompt},
            "parameters": {"size": size, "n": 1},
        }
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.post(submit_url, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise classify_http_error(self.name, resp.status_code, resp.text)
            task_id = resp.json().get("output", {}).get("task_id")
            if not task_id:
                raise ProviderError(f"[{self.name}] 未返回 task_id", provider_name=self.name)

            poll_url = f"{self.spec.base_url}/tasks/{task_id}"
            for _ in range(45):
                await asyncio.sleep(2.5)
                pr = await client.get(poll_url, headers={"Authorization": f"Bearer {self.spec.api_key}"})
                if pr.status_code >= 400:
                    raise classify_http_error(self.name, pr.status_code, pr.text)
                out = pr.json().get("output", {})
                status = out.get("task_status")
                if status == "SUCCEEDED":
                    results = out.get("results") or []
                    if not results or not results[0].get("url"):
                        raise ProviderError(f"[{self.name}] 任务成功但缺少图片 URL", provider_name=self.name)
                    await _download_to_file(results[0]["url"], out_path, timeout_sec=self.timeout_sec)
                    return ImageResult(
                        file_path=out_path,
                        provider_name=self.name,
                        model_name=self.model,
                        prompt_used=prompt,
                        width=width,
                        height=height,
                        meta={"task_id": task_id, "variant": variant},
                    )
                if status in ("FAILED", "CANCELED"):
                    raise ProviderError(f"[{self.name}] 生成失败: {out.get('message', status)}", provider_name=self.name)

        raise ProviderError(f"[{self.name}] 轮询超时", provider_name=self.name)


class GeminiImageProvider:
    """Google Imagen REST adapter."""

    def __init__(self, spec: ProviderSpec, timeout_sec: int = 90) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = False
        self.timeout_sec = timeout_sec

    @property
    def is_configured(self) -> bool:
        return self.spec.is_configured

    async def generate_image(
        self,
        *,
        prompt: str,
        shot_seq: int,
        shot_title: str,
        aspect_ratio: str,
        style_preset: str,
        out_path: Path,
        variant: int = 0,
    ) -> ImageResult:
        width, height = _aspect_to_size(aspect_ratio)
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:predict?key={self.spec.api_key}"
        )
        payload = {
            "instances": [{"prompt": prompt}],
            "parameters": {"sampleCount": 1, "aspectRatio": aspect_ratio},
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError(f"[{self.name}] 网络错误: {exc}", provider_name=self.name) from exc

        if resp.status_code >= 400:
            raise classify_http_error(self.name, resp.status_code, resp.text)

        try:
            b64 = resp.json()["predictions"][0]["bytesBase64Encoded"]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(base64.b64decode(b64))
        except (KeyError, IndexError, ValueError) as exc:
            raise ProviderError(f"[{self.name}] 解析 Imagen 响应失败: {exc}", provider_name=self.name) from exc

        return ImageResult(
            file_path=out_path,
            provider_name=self.name,
            model_name=self.model,
            prompt_used=prompt,
            width=width,
            height=height,
            meta={"variant": variant},
        )


class MockImageProvider:
    """Renders crisp stylized storyboard PNG keyframes locally using Pillow + Windows CJK fonts."""

    PALETTES = [
        ((15, 23, 42), (49, 46, 129), (245, 158, 11)),    # midnight indigo + warm amber
        ((17, 24, 39), (12, 74, 110), (56, 189, 248)),    # deep slate + arctic cyan
        ((30, 17, 43), (131, 24, 67), (251, 146, 60)),    # plum velvet + sunset coral
        ((10, 32, 29), (20, 83, 45), (250, 204, 21)),     # pine forest + golden glow
        ((28, 25, 23), (124, 45, 18), (253, 186, 116)),   # cocoa dark + fireplace gold
        ((15, 23, 42), (88, 28, 135), (244, 114, 182)),   # twilight + neon rose
    ]

    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = True

    @property
    def is_configured(self) -> bool:
        return self.spec.enabled

    def _render_sync(
        self,
        *,
        prompt: str,
        shot_seq: int,
        shot_title: str,
        aspect_ratio: str,
        style_preset: str,
        out_path: Path,
        variant: int,
    ) -> tuple[int, int]:
        w, h = _aspect_to_size(aspect_ratio)
        seed_int = int(hashlib.md5(f"{shot_seq}:{shot_title}:{variant}".encode("utf-8")).hexdigest()[:8], 16)
        c_top, c_bot, c_acc = self.PALETTES[(shot_seq - 1 + variant * 2) % len(self.PALETTES)]

        img = Image.new("RGB", (w, h), c_top)
        draw = ImageDraw.Draw(img, "RGBA")

        # Vertical smooth gradient
        for y in range(h):
            t = y / max(1, h - 1)
            r = int(c_top[0] + (c_bot[0] - c_top[0]) * t)
            g = int(c_top[1] + (c_bot[1] - c_top[1]) * t)
            b = int(c_top[2] + (c_bot[2] - c_top[2]) * t)
            draw.line([(0, y), (w, y)], fill=(r, g, b, 255))

        # Stylized glowing moon/sun orb + atmospheric rings
        orb_x = int(w * (0.72 if variant == 0 else 0.28))
        orb_y = int(h * 0.26)
        orb_r = int(min(w, h) * 0.14)
        for step in range(4, 0, -1):
            rr = int(orb_r * (0.7 + step * 0.45))
            alpha = max(12, 48 - step * 8)
            draw.ellipse(
                (orb_x - rr, orb_y - rr, orb_x + rr, orb_y + rr),
                fill=(c_acc[0], c_acc[1], c_acc[2], alpha),
            )
        draw.ellipse(
            (orb_x - orb_r // 2, orb_y - orb_r // 2, orb_x + orb_r // 2, orb_y + orb_r // 2),
            fill=(255, 250, 235, 230),
        )

        # Layered cinematic horizon silhouettes
        for layer_idx in range(3):
            base_y = int(h * (0.58 + layer_idx * 0.08))
            pts: list[tuple[int, int]] = [(0, h)]
            for x in range(0, w + 40, 40):
                amp = 32 + layer_idx * 14
                phase = (seed_int % 97) * 0.1 + layer_idx * 1.4
                wave = math.sin(x * 0.008 + phase) * amp + math.cos(x * 0.019 - phase) * (amp * 0.4)
                pts.append((x, int(base_y + wave)))
            pts.append((w, h))
            shade = 28 - layer_idx * 7
            draw.polygon(pts, fill=(shade, shade + 6, shade + 18, 175 + layer_idx * 25))

        # Subtle floating bokeh particles
        for i in range(28):
            px = (seed_int * (i + 3) * 37) % w
            py = (seed_int * (i + 7) * 53) % int(h * 0.72)
            pr = 2 + (i % 6)
            pa = 55 + (i * 19) % 130
            draw.ellipse((px - pr, py - pr, px + pr, py + pr), fill=(255, 245, 215, pa))

        # Rule-of-thirds storyboard guides
        guide_color = (255, 255, 255, 32)
        for frac in (1 / 3, 2 / 3):
            draw.line([(int(w * frac), 0), (int(w * frac), h)], fill=guide_color, width=1)
            draw.line([(0, int(h * frac)), (w, int(h * frac))], fill=guide_color, width=1)

        # Safe frame border
        pad = 36
        draw.rounded_rectangle(
            (pad, pad, w - pad, h - pad),
            radius=16,
            outline=(c_acc[0], c_acc[1], c_acc[2], 140),
            width=2,
        )

        # Bottom translucent storyboard card
        card_top = int(h * 0.68)
        draw.rounded_rectangle(
            (pad + 16, card_top, w - pad - 16, h - pad - 16),
            radius=14,
            fill=(10, 14, 24, 196),
            outline=(255, 255, 255, 35),
            width=1,
        )

        font_badge = _load_cjk_font(22)
        font_title = _load_cjk_font(34 if aspect_ratio == "16:9" else 30)
        font_body = _load_cjk_font(20)

        # Top badges
        variant_label = "A 候选" if variant == 0 else "B 候选"
        badge_text = f"SHOT {shot_seq:02d}  |  {variant_label}  |  {aspect_ratio}"
        draw.rounded_rectangle(
            (pad + 18, pad + 18, pad + 330, pad + 62),
            radius=10,
            fill=(c_acc[0], c_acc[1], c_acc[2], 225),
        )
        draw.text((pad + 34, pad + 26), badge_text, fill=(15, 23, 42, 255), font=font_badge)

        style_text = f"MOCK 演示帧 · {style_preset}"
        draw.rounded_rectangle(
            (w - pad - 340, pad + 18, w - pad - 18, pad + 62),
            radius=10,
            fill=(15, 23, 42, 185),
            outline=(255, 255, 255, 50),
            width=1,
        )
        draw.text((w - pad - 322, pad + 26), style_text[:18], fill=(241, 245, 249, 255), font=font_badge)

        # Title + wrapped prompt inside bottom card
        draw.text((pad + 42, card_top + 22), shot_title, fill=(255, 255, 255, 255), font=font_title)
        wrap_width = 44 if aspect_ratio == "16:9" else 24
        lines = textwrap.wrap(prompt, width=wrap_width)[:3]
        for li, line in enumerate(lines):
            draw.text(
                (pad + 42, card_top + 74 + li * 30),
                line,
                fill=(203, 213, 225, 240),
                font=font_body,
            )

        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, format="PNG")
        return w, h

    async def generate_image(
        self,
        *,
        prompt: str,
        shot_seq: int,
        shot_title: str,
        aspect_ratio: str,
        style_preset: str,
        out_path: Path,
        variant: int = 0,
    ) -> ImageResult:
        await asyncio.sleep(0.2 + variant * 0.08)
        w, h = await asyncio.to_thread(
            self._render_sync,
            prompt=prompt,
            shot_seq=shot_seq,
            shot_title=shot_title,
            aspect_ratio=aspect_ratio,
            style_preset=style_preset,
            out_path=out_path,
            variant=variant,
        )
        return ImageResult(
            file_path=out_path,
            provider_name=self.name,
            model_name=self.model,
            prompt_used=prompt,
            width=w,
            height=h,
            meta={"variant": variant, "variant_label": "A" if variant == 0 else "B"},
        )


def build_image_adapter(spec: ProviderSpec, timeout_sec: int = 90) -> Any:
    if spec.kind == "mock":
        return MockImageProvider(spec)
    if spec.kind == "dashscope_image":
        return DashScopeImageProvider(spec, timeout_sec=max(timeout_sec, 120))
    if spec.kind == "gemini_image":
        return GeminiImageProvider(spec, timeout_sec=timeout_sec)
    return OpenAICompatibleImageProvider(spec, timeout_sec=timeout_sec)
