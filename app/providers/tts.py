from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from app.config import ProviderSpec, resolve_binary, subprocess_kwargs
from app.providers.base import ProviderError, TTSResult, classify_http_error


async def generate_ambient_bgm(out_path: Path, total_duration: float) -> Path:
    """Generates a gentle warm ambient chord pad via FFmpeg aevalsrc."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.0, float(total_duration))
    fade_out_start = max(0.2, dur - 1.2)
    expr = (
        "0.12*sin(2*PI*220*t)*exp(-0.08*(t-4*floor(t/4)))"
        "+0.09*sin(2*PI*277.18*t)*exp(-0.08*(t-4*floor(t/4)))"
        "+0.08*sin(2*PI*329.63*t)*exp(-0.06*(t-4*floor(t/4)))"
        "+0.05*sin(2*PI*440*t)"
    )
    cmd = [
        resolve_binary("ffmpeg"),
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc={expr}:s=44100:d={dur:.2f}",
        "-af",
        f"lowpass=f=1200,afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out_start:.2f}:d=1.2",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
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
        raise ProviderError(f"BGM 合成失败: {stderr.decode('utf-8', errors='ignore')[-300:]}")
    return out_path


class OpenAICompatibleTTSProvider:
    def __init__(self, spec: ProviderSpec, timeout_sec: int = 60) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = False
        self.timeout_sec = timeout_sec

    @property
    def is_configured(self) -> bool:
        return self.spec.is_configured

    async def synthesize(
        self,
        *,
        text: str,
        out_path: Path,
        duration_hint: float = 3.0,
        variant: int = 0,
    ) -> TTSResult:
        headers = {
            "Authorization": f"Bearer {self.spec.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "voice": self.spec.voice,
            "input": text,
            "response_format": "mp3",
        }
        url = f"{self.spec.base_url}/audio/speech"
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise classify_http_error(self.name, resp.status_code, resp.text)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(resp.content)
        return TTSResult(
            file_path=out_path,
            provider_name=self.name,
            model_name=self.model,
            duration_sec=duration_hint,
        )


class MockTTSProvider:
    """Synthesizes a soft subtle chime per shot via FFmpeg lavfi so audio mixing is verified end-to-end."""

    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = True

    @property
    def is_configured(self) -> bool:
        return self.spec.enabled

    async def synthesize(
        self,
        *,
        text: str,
        out_path: Path,
        duration_hint: float = 3.0,
        variant: int = 0,
    ) -> TTSResult:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Soft gentle cue tone at shot start so real TTS isn't needed for demo playback
        freq = 523.25 if variant == 0 else 587.33
        dur = max(0.5, min(2.0, duration_hint * 0.45))
        cmd = [
            resolve_binary("ffmpeg"),
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={dur:.2f}:sample_rate=44100",
            "-af",
            f"volume=0.06,afade=t=in:st=0:d=0.05,afade=t=out:st={max(0.1, dur - 0.35):.2f}:d=0.35",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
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
            raise ProviderError(
                f"[{self.name}] FFmpeg 模拟音轨生成失败: {stderr.decode('utf-8', errors='ignore')[-250:]}",
                provider_name=self.name,
            )
        return TTSResult(
            file_path=out_path,
            provider_name=self.name,
            model_name=self.model,
            duration_sec=dur,
            meta={"text_preview": text[:40]},
        )


def build_tts_adapter(spec: ProviderSpec, timeout_sec: int = 60) -> Any:
    if spec.kind == "mock":
        return MockTTSProvider(spec)
    return OpenAICompatibleTTSProvider(spec, timeout_sec=timeout_sec)
