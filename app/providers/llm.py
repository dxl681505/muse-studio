from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from app.config import ProviderSpec
from app.providers.base import LLMResult, ProviderError, classify_http_error


def _extract_json_block(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


class OpenAICompatibleLLMProvider:
    """Works with DeepSeek, Volcengine Ark, DashScope Qwen, OpenAI, and OpenAI-compatible gateways."""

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

    async def generate_storyboard(
        self,
        *,
        topic: str,
        shot_count: int,
        aspect_ratio: str,
        style_preset: str,
        variant: int = 0,
    ) -> LLMResult:
        system_prompt = (
            "你是一位资深动画导演与分镜编剧。请根据用户主题输出严格合法的 JSON（不要输出多余解释），格式如下：\n"
            "{\n"
            '  "style_bible": {\n'
            '    "art_style": "统一画风描述",\n'
            '    "color_palette": "主色调与配色方案",\n'
            '    "lighting": "光影氛围",\n'
            '    "character_sheet": "主角/核心元素的固定外观描述（服饰、配色、特征）",\n'
            '    "negative_prompt": "需要避免的画面瑕疵"\n'
            "  },\n"
            '  "shots": [\n'
            "    {\n"
            '      "seq": 1,\n'
            '      "title": "分镜短标题",\n'
            '      "visual_prompt": "详细中文+关键英文构图描述，重复包含主角外观锚点以保证跨镜一致性",\n'
            '      "motion_prompt": "镜头运动与主体动态描述，如 slow zoom in / pan right / subtle snow falling",\n'
            '      "narration": "适合 3~5 秒读完的中文旁白字幕",\n'
            '      "duration_sec": 4.0\n'
            "    }\n"
            "  ]\n"
            "}\n"
        )
        user_prompt = (
            f"主题：{topic}\n"
            f"目标镜头数：{shot_count}\n"
            f"画幅比例：{aspect_ratio}\n"
            f"画风预设：{style_preset}\n"
            "请严格返回包含恰好 "
            f"{shot_count} 个分镜的 JSON。"
        )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.75 if variant == 0 else 0.9,
        }
        headers = {
            "Authorization": f"Bearer {self.spec.api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self.spec.base_url}/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError(f"[{self.name}] 网络错误: {exc}", provider_name=self.name) from exc

        if resp.status_code >= 400:
            raise classify_http_error(self.name, resp.status_code, resp.text)

        data = resp.json()
        try:
            raw_text = data["choices"][0]["message"]["content"]
            parsed = _extract_json_block(raw_text)
        except (KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
            raise ProviderError(
                f"[{self.name}] 返回内容不是合法分镜 JSON: {exc}", provider_name=self.name
            ) from exc

        style_bible = parsed.get("style_bible") or {}
        shots = parsed.get("shots") or []
        if not shots:
            raise ProviderError(f"[{self.name}] 返回的分镜列表为空", provider_name=self.name)

        normalized_shots: list[dict[str, Any]] = []
        for idx, shot in enumerate(shots[:shot_count], start=1):
            normalized_shots.append(
                {
                    "seq": idx,
                    "title": str(shot.get("title") or f"镜头 {idx}"),
                    "visual_prompt": str(shot.get("visual_prompt") or topic),
                    "motion_prompt": str(shot.get("motion_prompt") or "slow zoom in, gentle motion"),
                    "narration": str(shot.get("narration") or ""),
                    "duration_sec": max(2.0, min(12.0, float(shot.get("duration_sec", 4.0)))),
                }
            )

        return LLMResult(
            style_bible={
                "art_style": str(style_bible.get("art_style") or style_preset),
                "color_palette": str(style_bible.get("color_palette") or "暖金与深靛对比色"),
                "lighting": str(style_bible.get("lighting") or "电影感体积光与柔和轮廓光"),
                "character_sheet": str(style_bible.get("character_sheet") or "核心角色全片保持统一外观与服装"),
                "negative_prompt": str(style_bible.get("negative_prompt") or "水印, 畸变, 低清, 崩坏"),
            },
            shots=normalized_shots,
            provider_name=self.name,
            model_name=self.model,
            raw_text=raw_text,
        )


class MockLLMProvider:
    """Zero-key deterministic storyboard generator for local end-to-end verification."""

    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.label = spec.label
        self.model = spec.model
        self.is_mock = True

    @property
    def is_configured(self) -> bool:
        return self.spec.enabled

    async def generate_storyboard(
        self,
        *,
        topic: str,
        shot_count: int,
        aspect_ratio: str,
        style_preset: str,
        variant: int = 0,
    ) -> LLMResult:
        await asyncio.sleep(0.15)
        short_topic = topic.strip().splitlines()[0][:28]

        templates = [
            ("开场远景 · 氛围建立", "zoom_in, gentle floating particles, cinematic reveal", f"夜幕降临，关于「{short_topic}」的故事缓缓拉开序幕。"),
            ("中景推进 · 主角登场", "pan_right, soft breathing motion, warm light shimmer", "主角在柔和光影中转身出发，眼中闪烁着期待的光芒。"),
            ("特写聚焦 · 关键动作", "zoom_out, dramatic focus pull, sparkling highlights", "最令人心动的瞬间定格在画面中央，细节温度拉满。"),
            ("高潮全景 · 温暖落幕", "pan_left, drifting snow or dust motes, sweeping finale", "光芒洒满整个场景，所有美好此刻汇成难忘回忆。"),
            ("转场空镜 · 细节延伸", "zoom_in, parallax camera drift, ambient glow", "微风掠过街角与灯火，余韵仍在画面中轻轻流动。"),
            ("尾声定格 · 品牌收束", "zoom_out, calm steady settle, glowing bokeh", "画面渐渐安静下来，留下最温暖的收尾一帧。"),
        ]

        shots: list[dict[str, Any]] = []
        for idx in range(1, shot_count + 1):
            tpl_title, motion, narration = templates[(idx - 1) % len(templates)]
            shots.append(
                {
                    "seq": idx,
                    "title": f"镜{idx:02d} {tpl_title}",
                    "visual_prompt": (
                        f"围绕主题「{short_topic}」，{style_preset}，{aspect_ratio} 电影构图。"
                        f"第 {idx}/{shot_count} 镜：{tpl_title}，保持主角造型、服饰与配色完全统一，"
                        "背景层次丰富，景深自然，高细节插画质感。"
                    ),
                    "motion_prompt": motion,
                    "narration": narration,
                    "duration_sec": 3.5 if idx < shot_count else 4.0,
                }
            )

        return LLMResult(
            style_bible={
                "art_style": f"{style_preset}，精致光影与电影感构图",
                "color_palette": "暖琥珀金、午夜靛蓝、奶油高光、松霜墨绿" if variant == 0 else "绯红灯火、月光银白、暖棕木色、青黛暮色",
                "lighting": "主暖辅冷双色对比，柔和体积光与轻微丁达尔效应",
                "character_sheet": "主角保持统一服装配色、圆润比例与标志性配饰，跨所有分镜保持高度一致",
                "negative_prompt": "水印, 乱码文字, 肢体畸变, 低分辨率, 过曝失真",
            },
            shots=shots,
            provider_name=self.name,
            model_name=self.model,
            raw_text="mock-generated",
        )


def build_llm_adapter(spec: ProviderSpec, timeout_sec: int = 90) -> Any:
    if spec.kind == "mock":
        return MockLLMProvider(spec)
    return OpenAICompatibleLLMProvider(spec, timeout_sec=timeout_sec)
