from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ProviderError(RuntimeError):
    """Base error raised by a modality provider adapter."""

    def __init__(self, message: str, provider_name: str = "", status_code: int | None = None) -> None:
        super().__init__(message)
        self.provider_name = provider_name
        self.status_code = status_code


class QuotaExceededError(ProviderError):
    """Raised on HTTP 402/429 or explicit quota exhaustion responses."""


class ProviderNotConfiguredError(ProviderError):
    """Raised when no valid provider is configured for a capability."""


@dataclass
class ProviderAttempt:
    provider_name: str
    model_name: str
    success: bool
    latency_ms: int
    error: str | None = None


@dataclass
class LLMResult:
    style_bible: dict[str, str]
    shots: list[dict[str, Any]]
    provider_name: str
    model_name: str
    raw_text: str = ""
    latency_ms: int = 0


@dataclass
class ImageResult:
    file_path: Path
    provider_name: str
    model_name: str
    prompt_used: str
    width: int = 1280
    height: int = 720
    latency_ms: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class VideoResult:
    file_path: Path
    provider_name: str
    model_name: str
    motion_prompt: str
    duration_sec: float = 4.0
    latency_ms: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class TTSResult:
    file_path: Path
    provider_name: str
    model_name: str
    duration_sec: float = 0.0
    latency_ms: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


def classify_http_error(provider_name: str, status_code: int, body_text: str) -> ProviderError:
    lowered = (body_text or "").lower()
    if status_code in (402, 429) or any(
        kw in lowered for kw in ("quota", "insufficient", "rate limit", "rate_limit", "exceeded", "余额不足")
    ):
        return QuotaExceededError(
            f"[{provider_name}] 额度/限流触发 (HTTP {status_code}): {body_text[:240]}",
            provider_name=provider_name,
            status_code=status_code,
        )
    return ProviderError(
        f"[{provider_name}] 请求失败 (HTTP {status_code}): {body_text[:240]}",
        provider_name=provider_name,
        status_code=status_code,
    )
