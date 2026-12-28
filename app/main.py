from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import (
    ARTIFACTS_DIR,
    STATIC_DIR,
    get_provider_status,
    load_settings,
    read_env_settings,
    write_env_settings,
)
from app.db import StudioDB
from app.models import (
    ProjectCreateRequest,
    ProjectDetailOut,
    ProjectSummaryOut,
    RegenerateShotRequest,
    SelectAssetRequest,
    StoryboardUpdateRequest,
)
from app.orchestrator.engine import MasterOrchestrator


class EnvSettingsUpdateRequest(BaseModel):
    values: dict[str, str] = Field(default_factory=dict)
    clear_keys: list[str] = Field(default_factory=list)


def create_app(
    *,
    db_path: Path | None = None,
    artifacts_dir: Path | None = None,
) -> FastAPI:
    art_dir = Path(artifacts_dir) if artifacts_dir else ARTIFACTS_DIR
    art_dir.mkdir(parents=True, exist_ok=True)
    settings = load_settings()
    db = StudioDB(db_path=db_path, artifacts_dir=art_dir) if db_path else StudioDB(artifacts_dir=art_dir)
    orchestrator = MasterOrchestrator(db=db, settings=settings, artifacts_dir=art_dir)

    app = FastAPI(title="Muse Studio — Local Multimodal AI Orchestrator", version="0.1.0")
    app.state.db = db
    app.state.orchestrator = orchestrator
    app.state.settings = settings

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.mount("/artifacts", StaticFiles(directory=str(art_dir)), name="artifacts")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "muse-studio"}

    @app.get("/api/providers")
    async def providers() -> dict[str, Any]:
        return get_provider_status(orchestrator.settings)

    @app.get("/api/settings/env")
    async def get_env_settings() -> dict[str, Any]:
        return read_env_settings()

    @app.put("/api/settings/env")
    async def put_env_settings(req: EnvSettingsUpdateRequest) -> dict[str, Any]:
        updated = write_env_settings(req.values, clear_keys=req.clear_keys)
        orchestrator.reload_providers()
        return {
            "settings": updated,
            "providers": get_provider_status(orchestrator.settings),
        }

    @app.get("/api/projects", response_model=list[ProjectSummaryOut])
    async def list_projects() -> list[dict[str, Any]]:
        return db.list_projects()

    @app.post("/api/projects", response_model=ProjectDetailOut, status_code=201)
    async def create_project(req: ProjectCreateRequest) -> dict[str, Any]:
        proj = db.create_project(
            title=req.title.strip(),
            topic=req.topic.strip(),
            shot_count=req.shot_count,
            aspect_ratio=req.aspect_ratio,
            style_preset=req.style_preset.strip(),
            routing_mode=req.routing_mode,
            options={
                "enable_tts": req.enable_tts,
                "enable_bgm": req.enable_bgm,
                "burn_subtitles": req.burn_subtitles,
            },
        )
        orchestrator.start_scripting(proj["id"])
        detail = db.get_project_detail(proj["id"])
        return detail  # type: ignore[return-value]

    @app.get("/api/projects/{project_id}", response_model=ProjectDetailOut)
    async def get_project(project_id: str) -> dict[str, Any]:
        detail = db.get_project_detail(project_id)
        if not detail:
            raise HTTPException(status_code=404, detail="项目不存在")
        return detail

    @app.delete("/api/projects/{project_id}")
    async def delete_project(project_id: str) -> dict[str, Any]:
        deleted = db.delete_project(project_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="项目不存在")
        orchestrator.cleanup_project_artifacts(project_id)
        return {"deleted": True, "project_id": project_id}

    @app.put("/api/projects/{project_id}/storyboard", response_model=ProjectDetailOut)
    async def update_storyboard(project_id: str, req: StoryboardUpdateRequest) -> dict[str, Any]:
        try:
            return orchestrator.update_storyboard(project_id, req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/projects/{project_id}/approve-script", response_model=ProjectDetailOut)
    async def approve_script(project_id: str) -> dict[str, Any]:
        proj = db.get_project_row(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail="项目不存在")
        if not db.get_shots(project_id):
            raise HTTPException(status_code=400, detail="请先等待分镜生成完成")
        db.log_event(
            project_id=project_id,
            stage="IMAGES_GATE",
            message="人工卡点 #1 已批准 → 启动 Stage 2 并行风格生图",
            level="info",
        )
        orchestrator.start_images(project_id)
        return db.get_project_detail(project_id)  # type: ignore[return-value]

    @app.post("/api/projects/{project_id}/shots/{shot_id}/select-asset", response_model=ProjectDetailOut)
    async def select_asset(project_id: str, shot_id: str, req: SelectAssetRequest) -> dict[str, Any]:
        try:
            return orchestrator.select_asset(project_id, shot_id, req.asset_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/projects/{project_id}/shots/{shot_id}/regenerate-image", response_model=ProjectDetailOut)
    async def regenerate_image(
        project_id: str,
        shot_id: str,
        req: RegenerateShotRequest | None = None,
    ) -> dict[str, Any]:
        body = req or RegenerateShotRequest()
        try:
            return await orchestrator.regenerate_shot_image(
                project_id,
                shot_id,
                provider_override=body.provider_override,
                prompt_override=body.prompt_override,
                routing_mode=body.routing_mode,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/projects/{project_id}/approve-images", response_model=ProjectDetailOut)
    async def approve_images(project_id: str) -> dict[str, Any]:
        proj = db.get_project_row(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail="项目不存在")
        shots = db.get_shots(project_id)
        if not shots or any(not s.get("selected_image_id") for s in shots):
            raise HTTPException(status_code=400, detail="所有分镜都需要选定一张首帧图片后再批准")
        db.log_event(
            project_id=project_id,
            stage="VIDEOS_GATE",
            message="人工卡点 #2 已批准 → 启动 Stage 3 并行图生视频",
            level="info",
        )
        orchestrator.start_videos(project_id)
        return db.get_project_detail(project_id)  # type: ignore[return-value]

    @app.post("/api/projects/{project_id}/shots/{shot_id}/regenerate-video", response_model=ProjectDetailOut)
    async def regenerate_video(
        project_id: str,
        shot_id: str,
        req: RegenerateShotRequest | None = None,
    ) -> dict[str, Any]:
        body = req or RegenerateShotRequest()
        try:
            return await orchestrator.regenerate_shot_video(
                project_id,
                shot_id,
                provider_override=body.provider_override,
                prompt_override=body.prompt_override,
                routing_mode=body.routing_mode,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/projects/{project_id}/compose", response_model=ProjectDetailOut)
    async def compose(project_id: str) -> dict[str, Any]:
        proj = db.get_project_row(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail="项目不存在")
        shots = db.get_shots(project_id)
        if not shots or any(not s.get("selected_video_id") for s in shots):
            raise HTTPException(status_code=400, detail="所有分镜都需要选定一个视频片段后再合成")
        db.log_event(
            project_id=project_id,
            stage="COMPOSE_GATE",
            message="人工卡点 #3 已批准 → 启动 Stage 4 音视频与 FFmpeg 合成",
            level="info",
        )
        orchestrator.start_compose(project_id)
        return db.get_project_detail(project_id)  # type: ignore[return-value]

    return app


app = create_app()
