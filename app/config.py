from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

IS_FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
APP_ROOT = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent.parent

_custom_data_dir = os.getenv("MUSE_STUDIO_DATA_DIR", "").strip()
if _custom_data_dir:
    USER_DATA_DIR = Path(_custom_data_dir).expanduser().resolve()
elif IS_FROZEN:
    USER_DATA_DIR = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "MuseStudio"
else:
    USER_DATA_DIR = APP_ROOT

STATIC_DIR = RESOURCE_DIR / "app" / "static"
DEFAULT_CONFIG_PATH = RESOURCE_DIR / "config" / "providers.yaml"
ENV_EXAMPLE_PATH = RESOURCE_DIR / ".env.example"

CONFIG_PATH = (USER_DATA_DIR / "config" / "providers.yaml") if (IS_FROZEN or _custom_data_dir) else DEFAULT_CONFIG_PATH
ENV_PATH = USER_DATA_DIR / ".env"
DATA_DIR = USER_DATA_DIR / "data"
ARTIFACTS_DIR = DATA_DIR / "artifacts"
DB_PATH = DATA_DIR / "studio.db"
LOG_DIR = USER_DATA_DIR / "logs"

ENV_EDITABLE_FIELDS: list[dict[str, Any]] = [
    {"key": "STUDIO_PORT", "label": "本地控制台端口", "group": "基础", "secret": False, "default": "8765"},
    {"key": "DEEPSEEK_API_KEY", "label": "DeepSeek API Key（分镜编剧）", "group": "国内渠道", "secret": True},
    {"key": "DEEPSEEK_MODEL", "label": "DeepSeek 模型名", "group": "国内渠道", "secret": False, "default": "deepseek-chat"},
    {"key": "ARK_API_KEY", "label": "火山方舟 Ark API Key（豆包 / Seedream / Seedance）", "group": "国内渠道", "secret": True},
    {"key": "ARK_LLM_MODEL", "label": "方舟 LLM 模型 ID", "group": "国内渠道", "secret": False, "default": "doubao-1-5-pro-32k-250115"},
    {"key": "ARK_IMAGE_MODEL", "label": "方舟生图模型 ID", "group": "国内渠道", "secret": False, "default": "doubao-seedream-3-0-t2i-250415"},
    {"key": "ARK_VIDEO_MODEL", "label": "方舟视频模型 ID", "group": "国内渠道", "secret": False, "default": "doubao-seedance-1-0-lite-i2v-250428"},
    {"key": "DASHSCOPE_API_KEY", "label": "阿里百炼 DashScope API Key（通义万相）", "group": "国内渠道", "secret": True},
    {"key": "KLING_API_KEY", "label": "可灵 Kling API Key（图生视频）", "group": "国内渠道", "secret": True},
    {"key": "OPENAI_API_KEY", "label": "OpenAI API Key（GPT / gpt-image-1 / TTS）", "group": "海外渠道", "secret": True},
    {"key": "OPENAI_BASE_URL", "label": "OpenAI Base URL（可填兼容中转）", "group": "海外渠道", "secret": False, "default": "https://api.openai.com/v1"},
    {"key": "GEMINI_API_KEY", "label": "Google Gemini API Key（Imagen 3）", "group": "海外渠道", "secret": True},
    {"key": "FAL_API_KEY", "label": "Fal.ai API Key（海外视频聚合）", "group": "海外渠道", "secret": True},
]
ENV_EDITABLE_KEYS = {item["key"] for item in ENV_EDITABLE_FIELDS}


def ensure_user_workspace() -> None:
    """Create writable runtime directories and seed default config/.env on first launch."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if (IS_FROZEN or _custom_data_dir) and not CONFIG_PATH.exists() and DEFAULT_CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(DEFAULT_CONFIG_PATH, CONFIG_PATH)
    if not ENV_PATH.exists() and ENV_EXAMPLE_PATH.exists():
        ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ENV_EXAMPLE_PATH, ENV_PATH)


def resolve_binary(name: str) -> str:
    """Resolve bundled bin/<name>.exe first, then PATH, so installed builds need no system FFmpeg."""
    exe = f"{name}.exe" if sys.platform == "win32" and not name.lower().endswith(".exe") else name
    for base in (APP_ROOT / "bin", RESOURCE_DIR / "bin"):
        candidate = base / exe
        if candidate.exists():
            return str(candidate)
    found = shutil.which(name)
    return found or name


def subprocess_kwargs() -> dict[str, Any]:
    """Suppress Windows black console flashes when running FFmpeg/FFprobe from a GUI app."""
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _mask_secret(value: str) -> str:
    v = value.strip()
    if not v:
        return ""
    if len(v) <= 8:
        return "*" * len(v)
    return f"{v[:4]}...{v[-4:]}"


def _parse_env_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not path.exists():
        return parsed
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        parsed[k.strip()] = v.strip().strip('"').strip("'")
    return parsed


def read_env_settings() -> dict[str, Any]:
    file_vals = _parse_env_file(ENV_PATH)
    fields: list[dict[str, Any]] = []
    for meta in ENV_EDITABLE_FIELDS:
        key = meta["key"]
        raw = os.getenv(key, file_vals.get(key, meta.get("default", "")))
        is_secret = bool(meta["secret"])
        fields.append(
            {
                "key": key,
                "label": meta["label"],
                "group": meta["group"],
                "secret": is_secret,
                "is_set": bool(raw.strip()),
                "value": "" if is_secret else raw,
                "masked_value": _mask_secret(raw) if is_secret else raw,
                "default": meta.get("default", ""),
            }
        )
    return {
        "env_path": str(ENV_PATH),
        "data_dir": str(USER_DATA_DIR),
        "config_path": str(CONFIG_PATH),
        "is_frozen": IS_FROZEN,
        "ffmpeg_path": resolve_binary("ffmpeg"),
        "ffprobe_path": resolve_binary("ffprobe"),
        "fields": fields,
    }


def write_env_settings(updates: dict[str, str], clear_keys: list[str] | None = None) -> dict[str, Any]:
    """Persist editable env keys into ENV_PATH (UTF-8) and update os.environ for live hot-reload."""
    clear_set = {k for k in (clear_keys or []) if k in ENV_EDITABLE_KEYS}
    effective_updates: dict[str, str] = {}

    for k in clear_set:
        effective_updates[k] = ""

    for k, v in updates.items():
        if k not in ENV_EDITABLE_KEYS:
            continue
        cleaned = str(v).strip()
        if cleaned == "" and k not in clear_set:
            # Blank password input means "keep existing secret unchanged"
            continue
        effective_updates[k] = cleaned

    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = (
        ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    )
    remaining = dict(effective_updates)
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                new_lines.append(f"{k}={remaining.pop(k)}")
                continue
        new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip() != "":
            new_lines.append("")
        for k, v in remaining.items():
            new_lines.append(f"{k}={v}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    for k, v in effective_updates.items():
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)

    return read_env_settings()


ensure_user_workspace()
load_dotenv(ENV_PATH, override=False)


@dataclass
class ProviderSpec:
    name: str
    label: str
    kind: str
    capability: str
    enabled: bool = True
    region: str = "global"
    api_key_env: str | None = None
    base_url_env: str | None = None
    default_base_url: str | None = None
    model_env: str | None = None
    default_model: str = ""
    endpoint_env: str | None = None
    default_endpoint: str | None = None
    voice_env: str | None = None
    default_voice: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def api_key(self) -> str:
        if not self.api_key_env:
            return ""
        return os.getenv(self.api_key_env, "").strip()

    @property
    def base_url(self) -> str:
        val = os.getenv(self.base_url_env, "").strip() if self.base_url_env else ""
        return (val or self.default_base_url or "").rstrip("/")

    @property
    def model(self) -> str:
        val = os.getenv(self.model_env, "").strip() if self.model_env else ""
        return val or self.default_model

    @property
    def endpoint(self) -> str:
        val = os.getenv(self.endpoint_env, "").strip() if self.endpoint_env else ""
        return val or self.default_endpoint or ""

    @property
    def voice(self) -> str:
        val = os.getenv(self.voice_env, "").strip() if self.voice_env else ""
        return val or self.default_voice or "nova"

    @property
    def is_mock(self) -> bool:
        return self.kind == "mock"

    @property
    def is_configured(self) -> bool:
        if not self.enabled:
            return False
        if self.is_mock:
            return True
        return bool(self.api_key)

    def to_status_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "kind": self.kind,
            "capability": self.capability,
            "region": self.region,
            "model": self.model,
            "enabled": self.enabled,
            "is_mock": self.is_mock,
            "configured": self.is_configured,
            "api_key_env": self.api_key_env,
        }


@dataclass
class AppSettings:
    max_concurrency: int = 3
    request_timeout_sec: int = 90
    video_poll_timeout_sec: int = 300
    video_poll_interval_sec: int = 4
    default_routing_mode: str = "failover"
    providers: dict[str, list[ProviderSpec]] = field(default_factory=dict)


def load_settings(config_path: Path | None = None) -> AppSettings:
    target = config_path or (CONFIG_PATH if CONFIG_PATH.exists() else DEFAULT_CONFIG_PATH)
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    runtime = raw.get("runtime", {}) or {}
    raw_providers = raw.get("providers", {}) or {}

    providers: dict[str, list[ProviderSpec]] = {}
    for capability in ("llm", "image", "video", "tts"):
        specs: list[ProviderSpec] = []
        for entry in raw_providers.get(capability, []) or []:
            specs.append(
                ProviderSpec(
                    name=entry["name"],
                    label=entry.get("label", entry["name"]),
                    kind=entry["kind"],
                    capability=capability,
                    enabled=bool(entry.get("enabled", True)),
                    region=entry.get("region", "global"),
                    api_key_env=entry.get("api_key_env"),
                    base_url_env=entry.get("base_url_env"),
                    default_base_url=entry.get("default_base_url"),
                    model_env=entry.get("model_env"),
                    default_model=entry.get("default_model", ""),
                    endpoint_env=entry.get("endpoint_env"),
                    default_endpoint=entry.get("default_endpoint"),
                    voice_env=entry.get("voice_env"),
                    default_voice=entry.get("default_voice"),
                    raw=entry,
                )
            )
        providers[capability] = specs

    return AppSettings(
        max_concurrency=int(runtime.get("max_concurrency", 3)),
        request_timeout_sec=int(runtime.get("request_timeout_sec", 90)),
        video_poll_timeout_sec=int(runtime.get("video_poll_timeout_sec", 300)),
        video_poll_interval_sec=int(runtime.get("video_poll_interval_sec", 4)),
        default_routing_mode=str(runtime.get("default_routing_mode", "failover")),
        providers=providers,
    )


def get_provider_status(settings: AppSettings | None = None) -> dict[str, Any]:
    cfg = settings or load_settings()
    capabilities: dict[str, list[dict[str, Any]]] = {}
    real_active_total = 0
    for cap, specs in cfg.providers.items():
        items = [spec.to_status_dict() for spec in specs]
        capabilities[cap] = items
        real_active_total += sum(1 for item in items if item["configured"] and not item["is_mock"])
    return {
        "runtime": {
            "max_concurrency": cfg.max_concurrency,
            "default_routing_mode": cfg.default_routing_mode,
            "real_active_providers": real_active_total,
            "mode_label": "混合真实 API 已激活" if real_active_total > 0 else "零 Key 本地 Mock 演示模式",
            "is_frozen": IS_FROZEN,
        },
        "capabilities": capabilities,
    }
