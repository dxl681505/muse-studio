from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

ProjectStatus = Literal[
    "DRAFT",
    "SCRIPTING",
    "SCRIPT_REVIEW",
    "GENERATING_IMAGES",
    "IMAGES_REVIEW",
    "GENERATING_VIDEOS",
    "VIDEOS_REVIEW",
    "COMPOSING",
    "COMPLETED",
    "FAILED",
]

RoutingMode = Literal["failover", "race"]
AspectRatio = Literal["16:9", "9:16"]


class StyleBible(BaseModel):
    art_style: str = "电影感 3D 皮克斯卡通渲染"
    color_palette: str = "暖金灯光、深靛夜空、松柏翠绿、温暖朱红"
    lighting: str = "柔和体积光、边缘轮廓光、温暖环境漫反射"
    character_sheet: str = "主角形象保持统一服装、发型、配色与体型比例"
    negative_prompt: str = "文字水印, 低清晰度, 肢体畸变, 画面崩坏, 过度曝光"


class ProjectOptions(BaseModel):
    enable_tts: bool = True
    enable_bgm: bool = True
    burn_subtitles: bool = True


class ProjectCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    topic: str = Field(..., min_length=2, max_length=2000)
    shot_count: int = Field(default=4, ge=1, le=12)
    aspect_ratio: AspectRatio = "16:9"
    style_preset: str = Field(default="暖色调 3D 动画电影", max_length=120)
    routing_mode: RoutingMode = "failover"
    enable_tts: bool = True
    enable_bgm: bool = True
    burn_subtitles: bool = True


class ShotUpdateItem(BaseModel):
    id: str | None = None
    seq: int = Field(..., ge=1, le=50)
    title: str = Field(..., min_length=1, max_length=120)
    visual_prompt: str = Field(..., min_length=1, max_length=2000)
    motion_prompt: str = Field(..., min_length=1, max_length=500)
    narration: str = Field(default="", max_length=500)
    duration_sec: float = Field(default=4.0, ge=1.5, le=15.0)


class StoryboardUpdateRequest(BaseModel):
    style_bible: StyleBible
    shots: list[ShotUpdateItem] = Field(..., min_length=1, max_length=12)


class SelectAssetRequest(BaseModel):
    asset_id: str = Field(..., min_length=1)


class RegenerateShotRequest(BaseModel):
    provider_override: str | None = None
    prompt_override: str | None = None
    routing_mode: RoutingMode | None = None


class AssetOut(BaseModel):
    id: str
    project_id: str
    shot_id: str | None = None
    kind: str
    provider_name: str
    model_name: str
    file_path: str
    url_path: str
    meta: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ShotOut(BaseModel):
    id: str
    project_id: str
    seq: int
    title: str
    visual_prompt: str
    motion_prompt: str
    narration: str
    duration_sec: float
    selected_image_id: str | None = None
    selected_video_id: str | None = None
    status: str
    error_message: str | None = None
    images: list[AssetOut] = Field(default_factory=list)
    videos: list[AssetOut] = Field(default_factory=list)
    audios: list[AssetOut] = Field(default_factory=list)


class EventLogOut(BaseModel):
    id: int
    project_id: str
    shot_id: str | None = None
    stage: str
    level: str
    provider_name: str | None = None
    message: str
    created_at: str


class ProjectSummaryOut(BaseModel):
    id: str
    title: str
    topic: str
    shot_count: int
    aspect_ratio: str
    style_preset: str
    routing_mode: str
    status: str
    final_video_url: str | None = None
    created_at: str
    updated_at: str


class ProjectDetailOut(ProjectSummaryOut):
    options: ProjectOptions
    style_bible: StyleBible | None = None
    final_video_path: str | None = None
    subtitle_path: str | None = None
    subtitle_url: str | None = None
    error_message: str | None = None
    shots: list[ShotOut] = Field(default_factory=list)
    project_assets: list[AssetOut] = Field(default_factory=list)
    logs: list[EventLogOut] = Field(default_factory=list)
