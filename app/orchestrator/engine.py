from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from app.config import ARTIFACTS_DIR, AppSettings, load_settings
from app.db import StudioDB
from app.models import StoryboardUpdateRequest
from app.orchestrator.composer import ShotClipInput, compose_final_video
from app.providers.base import ImageResult, LLMResult, ProviderError, TTSResult, VideoResult
from app.providers.image import build_image_adapter
from app.providers.llm import build_llm_adapter
from app.providers.router import CapabilityRouter
from app.providers.tts import build_tts_adapter
from app.providers.video import build_video_adapter


def _inject_style_bible(visual_prompt: str, style_bible: dict[str, Any] | None) -> str:
    if not style_bible:
        return visual_prompt
    parts = [visual_prompt.strip()]
    art = style_bible.get("art_style")
    palette = style_bible.get("color_palette")
    lighting = style_bible.get("lighting")
    char_sheet = style_bible.get("character_sheet")
    if art:
        parts.append(f"画风: {art}")
    if palette:
        parts.append(f"配色: {palette}")
    if lighting:
        parts.append(f"光影: {lighting}")
    if char_sheet:
        parts.append(f"角色一致性: {char_sheet}")
    return " | ".join(parts)


class MasterOrchestrator:
    """The '1 Master' coordinator dispatching parallel specialist workers with HITL approval gates."""

    def __init__(
        self,
        db: StudioDB | None = None,
        settings: AppSettings | None = None,
        artifacts_dir: Path = ARTIFACTS_DIR,
    ) -> None:
        self.db = db or StudioDB(artifacts_dir=artifacts_dir)
        self.settings = settings or load_settings()
        self.artifacts_dir = Path(artifacts_dir)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._semaphore = asyncio.Semaphore(max(1, self.settings.max_concurrency))
        self._tasks: dict[str, asyncio.Task[None]] = {}

        self.reload_providers()

    def reload_providers(self) -> None:
        self.settings = load_settings()
        self._semaphore = asyncio.Semaphore(max(1, self.settings.max_concurrency))
        self.llm_router: CapabilityRouter[LLMResult] = CapabilityRouter(
            "llm",
            [
                build_llm_adapter(s, timeout_sec=self.settings.request_timeout_sec)
                for s in self.settings.providers.get("llm", [])
            ],
        )
        self.image_router: CapabilityRouter[ImageResult] = CapabilityRouter(
            "image",
            [
                build_image_adapter(s, timeout_sec=self.settings.request_timeout_sec)
                for s in self.settings.providers.get("image", [])
            ],
        )
        self.video_router: CapabilityRouter[VideoResult] = CapabilityRouter(
            "video",
            [
                build_video_adapter(
                    s,
                    poll_timeout=self.settings.video_poll_timeout_sec,
                    poll_interval=self.settings.video_poll_interval_sec,
                )
                for s in self.settings.providers.get("video", [])
            ],
        )
        self.tts_router: CapabilityRouter[TTSResult] = CapabilityRouter(
            "tts",
            [
                build_tts_adapter(s, timeout_sec=60)
                for s in self.settings.providers.get("tts", [])
            ],
        )

    def project_dir(self, project_id: str) -> Path:
        p = self.artifacts_dir / project_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    def cleanup_project_artifacts(self, project_id: str) -> None:
        p = self.artifacts_dir / project_id
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)

    def _spawn(self, key: str, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks[key] = task

        def _done(_t: asyncio.Task[None]) -> None:
            self._tasks.pop(key, None)

        task.add_done_callback(_done)

    async def _log(
        self,
        project_id: str,
        stage: str,
        message: str,
        level: str = "info",
        shot_id: str | None = None,
        provider_name: str | None = None,
    ) -> None:
        self.db.log_event(
            project_id=project_id,
            stage=stage,
            message=message,
            level=level,
            shot_id=shot_id,
            provider_name=provider_name,
        )

    def _make_router_callback(self, project_id: str, stage: str, shot_id: str | None = None):
        async def _cb(level: str, message: str, provider_name: str | None) -> None:
            await self._log(
                project_id=project_id,
                stage=stage,
                message=message,
                level=level,
                shot_id=shot_id,
                provider_name=provider_name,
            )

        return _cb

    # ---------- Stage 1: Script & Storyboard ----------

    def start_scripting(self, project_id: str) -> None:
        self.db.update_project(project_id, status="SCRIPTING", error_message=None)
        self._spawn(f"script:{project_id}", self._run_scripting(project_id))

    async def _run_scripting(self, project_id: str) -> None:
        proj = self.db.get_project_row(project_id)
        if not proj:
            return
        await self._log(
            project_id,
            "SCRIPTING",
            f"主控调度 → 分镜编剧 Worker：主题「{proj['topic'][:40]}」，共 {proj['shot_count']} 镜",
        )
        try:
            async def _call(adapter: Any, variant: int) -> LLMResult:
                return await adapter.generate_storyboard(
                    topic=proj["topic"],
                    shot_count=int(proj["shot_count"]),
                    aspect_ratio=proj["aspect_ratio"],
                    style_preset=proj["style_preset"],
                    variant=variant,
                )

            results, _ = await self.llm_router.execute(
                _call,
                routing_mode="failover",
                on_event=self._make_router_callback(project_id, "SCRIPTING"),
            )
            res = results[0]
            self.db.update_project(
                project_id,
                style_bible_json=json.dumps(res.style_bible, ensure_ascii=False),
                status="SCRIPT_REVIEW",
                error_message=None,
            )
            self.db.replace_shots(project_id, res.shots)
            await self._log(
                project_id,
                "SCRIPT_REVIEW",
                f"分镜拆解完成（渠道: {res.provider_name}, 耗时: {res.latency_ms}ms），等待人工审核确认",
                level="success",
                provider_name=res.provider_name,
            )
        except Exception as exc:
            self.db.update_project(project_id, status="FAILED", error_message=str(exc))
            await self._log(project_id, "SCRIPTING", f"分镜生成失败: {exc}", level="error")

    def update_storyboard(self, project_id: str, payload: StoryboardUpdateRequest) -> dict[str, Any]:
        proj = self.db.get_project_row(project_id)
        if not proj:
            raise KeyError("项目不存在")
        self.db.update_project(
            project_id,
            style_bible_json=json.dumps(payload.style_bible.model_dump(), ensure_ascii=False),
        )
        ordered = sorted(payload.shots, key=lambda s: s.seq)
        shot_dicts = [
            {
                "id": s.id,
                "seq": idx,
                "title": s.title,
                "visual_prompt": s.visual_prompt,
                "motion_prompt": s.motion_prompt,
                "narration": s.narration,
                "duration_sec": s.duration_sec,
            }
            for idx, s in enumerate(ordered, start=1)
        ]
        self.db.replace_shots(project_id, shot_dicts)
        self.db.log_event(
            project_id=project_id,
            stage="SCRIPT_REVIEW",
            message=f"已保存人工修订：画风圣经 + {len(shot_dicts)} 个分镜",
            level="info",
        )
        return self.db.get_project_detail(project_id)  # type: ignore[return-value]

    # ---------- Stage 2: Parallel Style-Consistent Image Generation ----------

    def start_images(self, project_id: str) -> None:
        self.db.update_project(project_id, status="GENERATING_IMAGES", error_message=None)
        self._spawn(f"images:{project_id}", self._run_all_images(project_id))

    async def _run_single_shot_image(
        self,
        project_id: str,
        shot: dict[str, Any],
        *,
        routing_mode: str,
        provider_override: str | None = None,
        prompt_override: str | None = None,
    ) -> None:
        proj = self.db.get_project_row(project_id)
        if not proj:
            return
        style_bible = json.loads(proj["style_bible_json"]) if proj.get("style_bible_json") else None
        base_prompt = (prompt_override or shot["visual_prompt"]).strip()
        full_prompt = _inject_style_bible(base_prompt, style_bible)
        img_dir = self.project_dir(project_id) / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        self.db.update_shot(shot["id"], status="IMAGE_RUNNING", error_message=None)

        async with self._semaphore:
            try:
                async def _call(adapter: Any, variant: int) -> ImageResult:
                    token = uuid.uuid4().hex[:6]
                    out_path = img_dir / f"shot_{shot['seq']:02d}_{adapter.name}_v{variant + 1}_{token}.png"
                    return await adapter.generate_image(
                        prompt=full_prompt,
                        shot_seq=int(shot["seq"]),
                        shot_title=shot["title"],
                        aspect_ratio=proj["aspect_ratio"],
                        style_preset=proj["style_preset"],
                        out_path=out_path,
                        variant=variant,
                    )

                results, _ = await self.image_router.execute(
                    _call,
                    routing_mode=routing_mode,
                    provider_override=provider_override,
                    on_event=self._make_router_callback(project_id, "GENERATING_IMAGES", shot["id"]),
                )

                winner_asset_id: str | None = None
                for idx, res in enumerate(results):
                    asset = self.db.add_asset(
                        project_id=project_id,
                        shot_id=shot["id"],
                        kind="image",
                        provider_name=res.provider_name,
                        model_name=res.model_name,
                        file_path=str(res.file_path),
                        meta={**res.meta, "latency_ms": res.latency_ms, "width": res.width, "height": res.height},
                    )
                    if idx == 0:
                        winner_asset_id = asset["id"]

                self.db.update_shot(
                    shot["id"],
                    selected_image_id=winner_asset_id,
                    status="IMAGE_READY",
                    error_message=None,
                )
                await self._log(
                    project_id,
                    "GENERATING_IMAGES",
                    f"镜头 #{shot['seq']:02d} 首帧图就绪，共 {len(results)} 个候选（默认选中 {results[0].provider_name}）",
                    level="success",
                    shot_id=shot["id"],
                    provider_name=results[0].provider_name,
                )
            except Exception as exc:
                self.db.update_shot(shot["id"], status="IMAGE_FAILED", error_message=str(exc))
                await self._log(
                    project_id,
                    "GENERATING_IMAGES",
                    f"镜头 #{shot['seq']:02d} 生图失败: {exc}",
                    level="error",
                    shot_id=shot["id"],
                )
                raise

    async def _run_all_images(self, project_id: str) -> None:
        proj = self.db.get_project_row(project_id)
        shots = self.db.get_shots(project_id)
        if not proj or not shots:
            self.db.update_project(project_id, status="FAILED", error_message="没有可生成的分镜")
            return
        mode = proj.get("routing_mode", "failover")
        await self._log(
            project_id,
            "GENERATING_IMAGES",
            f"并发派发 {len(shots)} 个生图任务（路由模式: {mode}，并发上限: {self.settings.max_concurrency}）",
        )
        outcomes = await asyncio.gather(
            *(self._run_single_shot_image(project_id, s, routing_mode=mode) for s in shots),
            return_exceptions=True,
        )
        failures = [o for o in outcomes if isinstance(o, Exception)]
        if len(failures) == len(shots):
            self.db.update_project(project_id, status="FAILED", error_message=str(failures[0]))
            return
        self.db.update_project(project_id, status="IMAGES_REVIEW", error_message=None)
        await self._log(
            project_id,
            "IMAGES_REVIEW",
            f"批量首帧图完成（成功 {len(shots) - len(failures)}/{len(shots)}），请挑选满意候选或单镜重抽后批准",
            level="success" if not failures else "warning",
        )

    async def regenerate_shot_image(
        self,
        project_id: str,
        shot_id: str,
        *,
        provider_override: str | None = None,
        prompt_override: str | None = None,
        routing_mode: str | None = None,
    ) -> dict[str, Any]:
        proj = self.db.get_project_row(project_id)
        shot = self.db.get_shot(shot_id)
        if not proj or not shot or shot["project_id"] != project_id:
            raise KeyError("项目或分镜不存在")
        if prompt_override:
            self.db.update_shot(shot_id, visual_prompt=prompt_override.strip())
            shot["visual_prompt"] = prompt_override.strip()
        mode = routing_mode or ("failover" if provider_override else proj.get("routing_mode", "failover"))
        await self._log(
            project_id,
            "IMAGES_REVIEW",
            f"触发镜头 #{shot['seq']:02d} 单镜重抽（渠道: {provider_override or mode}）",
            shot_id=shot_id,
        )
        await self._run_single_shot_image(
            project_id,
            shot,
            routing_mode=mode,
            provider_override=provider_override,
            prompt_override=prompt_override,
        )
        return self.db.get_project_detail(project_id)  # type: ignore[return-value]

    # ---------- Stage 3: Parallel Image-to-Video Generation ----------

    def start_videos(self, project_id: str) -> None:
        self.db.update_project(project_id, status="GENERATING_VIDEOS", error_message=None)
        self._spawn(f"videos:{project_id}", self._run_all_videos(project_id))

    async def _run_single_shot_video(
        self,
        project_id: str,
        shot: dict[str, Any],
        *,
        routing_mode: str,
        provider_override: str | None = None,
        prompt_override: str | None = None,
    ) -> None:
        proj = self.db.get_project_row(project_id)
        if not proj:
            return
        img_id = shot.get("selected_image_id")
        img_asset = self.db.get_asset(img_id) if img_id else None
        if not img_asset or not Path(img_asset["file_path"]).exists():
            raise ProviderError(f"镜头 #{shot['seq']:02d} 缺少已批准的首帧图片")

        motion_prompt = (prompt_override or shot["motion_prompt"]).strip()
        vid_dir = self.project_dir(project_id) / "videos"
        vid_dir.mkdir(parents=True, exist_ok=True)
        self.db.update_shot(shot["id"], status="VIDEO_RUNNING", error_message=None)

        async with self._semaphore:
            try:
                async def _call(adapter: Any, variant: int) -> VideoResult:
                    token = uuid.uuid4().hex[:6]
                    out_path = vid_dir / f"shot_{shot['seq']:02d}_{adapter.name}_v{variant + 1}_{token}.mp4"
                    return await adapter.generate_video(
                        image_path=Path(img_asset["file_path"]),
                        motion_prompt=motion_prompt,
                        duration_sec=float(shot.get("duration_sec", 4.0)),
                        aspect_ratio=proj["aspect_ratio"],
                        out_path=out_path,
                        variant=variant,
                    )

                results, _ = await self.video_router.execute(
                    _call,
                    routing_mode=routing_mode,
                    provider_override=provider_override,
                    on_event=self._make_router_callback(project_id, "GENERATING_VIDEOS", shot["id"]),
                )

                winner_asset_id: str | None = None
                for idx, res in enumerate(results):
                    asset = self.db.add_asset(
                        project_id=project_id,
                        shot_id=shot["id"],
                        kind="video",
                        provider_name=res.provider_name,
                        model_name=res.model_name,
                        file_path=str(res.file_path),
                        meta={**res.meta, "latency_ms": res.latency_ms, "duration_sec": res.duration_sec},
                    )
                    if idx == 0:
                        winner_asset_id = asset["id"]

                self.db.update_shot(
                    shot["id"],
                    selected_video_id=winner_asset_id,
                    status="VIDEO_READY",
                    error_message=None,
                )
                await self._log(
                    project_id,
                    "GENERATING_VIDEOS",
                    f"镜头 #{shot['seq']:02d} 视频片段就绪，共 {len(results)} 个候选（默认选中 {results[0].provider_name}）",
                    level="success",
                    shot_id=shot["id"],
                    provider_name=results[0].provider_name,
                )
            except Exception as exc:
                self.db.update_shot(shot["id"], status="VIDEO_FAILED", error_message=str(exc))
                await self._log(
                    project_id,
                    "GENERATING_VIDEOS",
                    f"镜头 #{shot['seq']:02d} 视频生成失败: {exc}",
                    level="error",
                    shot_id=shot["id"],
                )
                raise

    async def _run_all_videos(self, project_id: str) -> None:
        proj = self.db.get_project_row(project_id)
        shots = self.db.get_shots(project_id)
        if not proj or not shots:
            self.db.update_project(project_id, status="FAILED", error_message="没有可生成的分镜")
            return
        mode = proj.get("routing_mode", "failover")
        await self._log(
            project_id,
            "GENERATING_VIDEOS",
            f"并发派发 {len(shots)} 个图生视频任务（路由模式: {mode}，并发上限: {self.settings.max_concurrency}）",
        )
        outcomes = await asyncio.gather(
            *(self._run_single_shot_video(project_id, s, routing_mode=mode) for s in shots),
            return_exceptions=True,
        )
        failures = [o for o in outcomes if isinstance(o, Exception)]
        if len(failures) == len(shots):
            self.db.update_project(project_id, status="FAILED", error_message=str(failures[0]))
            return
        self.db.update_project(project_id, status="VIDEOS_REVIEW", error_message=None)
        await self._log(
            project_id,
            "VIDEOS_REVIEW",
            f"并行图生视频完成（成功 {len(shots) - len(failures)}/{len(shots)}），请预览后批准进入 FFmpeg 合成",
            level="success" if not failures else "warning",
        )

    async def regenerate_shot_video(
        self,
        project_id: str,
        shot_id: str,
        *,
        provider_override: str | None = None,
        prompt_override: str | None = None,
        routing_mode: str | None = None,
    ) -> dict[str, Any]:
        proj = self.db.get_project_row(project_id)
        shot = self.db.get_shot(shot_id)
        if not proj or not shot or shot["project_id"] != project_id:
            raise KeyError("项目或分镜不存在")
        if prompt_override:
            self.db.update_shot(shot_id, motion_prompt=prompt_override.strip())
            shot["motion_prompt"] = prompt_override.strip()
        mode = routing_mode or ("failover" if provider_override else proj.get("routing_mode", "failover"))
        await self._log(
            project_id,
            "VIDEOS_REVIEW",
            f"触发镜头 #{shot['seq']:02d} 单镜视频重生成（渠道: {provider_override or mode}）",
            shot_id=shot_id,
        )
        await self._run_single_shot_video(
            project_id,
            shot,
            routing_mode=mode,
            provider_override=provider_override,
            prompt_override=prompt_override,
        )
        return self.db.get_project_detail(project_id)  # type: ignore[return-value]

    # ---------- Stage 4: TTS + BGM + FFmpeg Multi-Shot Composition ----------

    def start_compose(self, project_id: str) -> None:
        self.db.update_project(project_id, status="COMPOSING", error_message=None)
        self._spawn(f"compose:{project_id}", self._run_compose(project_id))

    async def _run_compose(self, project_id: str) -> None:
        proj = self.db.get_project_row(project_id)
        shots = self.db.get_shots(project_id)
        if not proj or not shots:
            self.db.update_project(project_id, status="FAILED", error_message="没有可合成的分镜")
            return
        options = json.loads(proj.get("options_json") or "{}")
        enable_tts = bool(options.get("enable_tts", True))
        enable_bgm = bool(options.get("enable_bgm", True))
        burn_subtitles = bool(options.get("burn_subtitles", True))

        await self._log(
            project_id,
            "COMPOSING",
            f"开始合成成片（TTS={enable_tts}, BGM={enable_bgm}, 字幕烧录={burn_subtitles}）",
        )
        try:
            audio_dir = self.project_dir(project_id) / "audio"
            audio_dir.mkdir(parents=True, exist_ok=True)
            clips: list[ShotClipInput] = []

            for shot in shots:
                vid_id = shot.get("selected_video_id")
                vid_asset = self.db.get_asset(vid_id) if vid_id else None
                if not vid_asset or not Path(vid_asset["file_path"]).exists():
                    raise ProviderError(f"镜头 #{shot['seq']:02d} 缺少已选定的视频片段")

                tts_path: Path | None = None
                narration = (shot.get("narration") or "").strip()
                if enable_tts and narration:
                    token = uuid.uuid4().hex[:6]

                    async def _tts_call(adapter: Any, variant: int) -> TTSResult:
                        ext = "aac" if adapter.is_mock else "mp3"
                        out = audio_dir / f"tts_{shot['seq']:02d}_{token}.{ext}"
                        return await adapter.synthesize(
                            text=narration,
                            out_path=out,
                            duration_hint=float(shot.get("duration_sec", 4.0)),
                            variant=variant,
                        )

                    tts_results, _ = await self.tts_router.execute(
                        _tts_call,
                        routing_mode="failover",
                        on_event=self._make_router_callback(project_id, "COMPOSING", shot["id"]),
                    )
                    tts_res = tts_results[0]
                    tts_path = tts_res.file_path
                    self.db.add_asset(
                        project_id=project_id,
                        shot_id=shot["id"],
                        kind="audio",
                        provider_name=tts_res.provider_name,
                        model_name=tts_res.model_name,
                        file_path=str(tts_path),
                        meta={"duration_sec": tts_res.duration_sec},
                    )

                clips.append(
                    ShotClipInput(
                        seq=int(shot["seq"]),
                        video_path=Path(vid_asset["file_path"]),
                        narration=narration,
                        tts_path=tts_path,
                    )
                )

            result = await compose_final_video(
                clips=clips,
                project_dir=self.project_dir(project_id),
                aspect_ratio=proj["aspect_ratio"],
                enable_bgm=enable_bgm,
                burn_subtitles=burn_subtitles,
            )

            self.db.add_asset(
                project_id=project_id,
                shot_id=None,
                kind="final_video",
                provider_name="ffmpeg",
                model_name="libx264+aac+xfade",
                file_path=str(result.final_video_path),
                meta={
                    "duration_sec": round(result.duration_sec, 2),
                    "width": result.width,
                    "height": result.height,
                    "transition_sec": round(result.transition_sec, 2),
                },
            )
            self.db.add_asset(
                project_id=project_id,
                shot_id=None,
                kind="subtitle",
                provider_name="orchestrator",
                model_name="utf8-srt",
                file_path=str(result.subtitle_path),
                meta={},
            )
            self.db.update_project(
                project_id,
                status="COMPLETED",
                final_video_path=str(result.final_video_path),
                subtitle_path=str(result.subtitle_path),
                error_message=None,
            )
            await self._log(
                project_id,
                "COMPLETED",
                f"成片合成完毕！时长 {result.duration_sec:.2f}s，分辨率 {result.width}x{result.height}",
                level="success",
                provider_name="ffmpeg",
            )
        except Exception as exc:
            self.db.update_project(project_id, status="FAILED", error_message=str(exc))
            await self._log(project_id, "COMPOSING", f"FFmpeg 合成失败: {exc}", level="error")

    def select_asset(self, project_id: str, shot_id: str, asset_id: str) -> dict[str, Any]:
        shot = self.db.get_shot(shot_id)
        asset = self.db.get_asset(asset_id)
        if not shot or shot["project_id"] != project_id:
            raise KeyError("分镜不存在")
        if not asset or asset["shot_id"] != shot_id:
            raise KeyError("候选资产不存在或不属于该分镜")
        if asset["kind"] == "image":
            self.db.update_shot(shot_id, selected_image_id=asset_id)
        elif asset["kind"] == "video":
            self.db.update_shot(shot_id, selected_video_id=asset_id)
        else:
            raise ValueError("仅支持选择 image 或 video 候选资产")
        self.db.log_event(
            project_id=project_id,
            shot_id=shot_id,
            stage="REVIEW",
            message=f"镜头 #{shot['seq']:02d} 切换选中 {asset['kind']} 候选（渠道: {asset['provider_name']}）",
            provider_name=asset["provider_name"],
        )
        return self.db.get_project_detail(project_id)  # type: ignore[return-value]
