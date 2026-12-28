from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.providers.base import QuotaExceededError
from app.providers.router import CapabilityRouter


class _FakeAdapter:
    def __init__(self, name: str, *, is_mock: bool = False, delay: float = 0.0, fail: Exception | None = None):
        self.name = name
        self.label = name
        self.model = f"{name}-model"
        self.is_mock = is_mock
        self.is_configured = True
        self.delay = delay
        self.fail = fail


def test_router_failover_on_quota_exceeded() -> None:
    events: list[tuple[str, str, str | None]] = []

    async def on_event(level: str, msg: str, prov: str | None) -> None:
        events.append((level, msg, prov))

    adapters = [
        _FakeAdapter("primary_api", fail=QuotaExceededError("HTTP 429 quota exceeded", "primary_api", 429)),
        _FakeAdapter("backup_api", delay=0.01),
    ]
    router: CapabilityRouter[str] = CapabilityRouter("image", adapters)

    async def call_fn(adapter: _FakeAdapter, variant: int) -> str:
        if adapter.fail:
            raise adapter.fail
        await asyncio.sleep(adapter.delay)
        return f"ok:{adapter.name}:v{variant}"

    results, attempts = asyncio.run(router.execute(call_fn, routing_mode="failover", on_event=on_event))
    assert results == ["ok:backup_api:v0"]
    assert len(attempts) == 2
    assert attempts[0].success is False and attempts[1].success is True
    assert any("primary_api" in msg and "backup_api" in msg for _, msg, _ in events)


def test_router_race_returns_multiple_sorted_by_speed() -> None:
    adapters = [
        _FakeAdapter("slow_provider", delay=0.12),
        _FakeAdapter("fast_provider", delay=0.01),
    ]
    router: CapabilityRouter[str] = CapabilityRouter("video", adapters)

    async def call_fn(adapter: _FakeAdapter, variant: int) -> str:
        await asyncio.sleep(adapter.delay)
        return f"winner:{adapter.name}:v{variant}"

    results, attempts = asyncio.run(router.execute(call_fn, routing_mode="race"))
    assert len(results) == 2
    assert results[0].startswith("winner:fast_provider")
    assert results[1].startswith("winner:slow_provider")
    assert all(a.success for a in attempts)


def _wait_for_status(client: TestClient, project_id: str, targets: set[str], timeout_sec: float = 90.0) -> dict:
    deadline = time.time() + timeout_sec
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/projects/{project_id}")
        assert r.status_code == 200
        last = r.json()
        if last["status"] in targets:
            return last
        if last["status"] == "FAILED":
            raise AssertionError(f"Project failed unexpectedly: {last.get('error_message')} logs={last.get('logs')}")
        time.sleep(0.35)
    raise AssertionError(f"Timeout waiting for {targets}, last status={last.get('status')}")


def _ffprobe_json(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout)


def test_full_end_to_end_pipeline_race_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "test_studio.db"
    artifacts_dir = tmp_path / "artifacts"
    app = create_app(db_path=db_path, artifacts_dir=artifacts_dir)

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/api/health").json()["status"] == "ok"
        assert "capabilities" in client.get("/api/providers").json()

        # 1. Create project (3 shots, race mode, TTS + BGM + subtitle burn-in)
        create_resp = client.post(
            "/api/projects",
            json={
                "title": "雪夜圣诞小屋测试",
                "topic": "温暖雪夜中圣诞老人和小橘猫在姜饼屋前拆礼物",
                "shot_count": 3,
                "aspect_ratio": "16:9",
                "style_preset": "暖色调 3D 动画电影",
                "routing_mode": "race",
                "enable_tts": True,
                "enable_bgm": True,
                "burn_subtitles": True,
            },
        )
        assert create_resp.status_code == 201
        pid = create_resp.json()["id"]

        # Wait Stage 1
        proj = _wait_for_status(client, pid, {"SCRIPT_REVIEW"}, timeout_sec=30.0)
        assert len(proj["shots"]) == 3
        assert proj["style_bible"] is not None

        # Edit shot #1 narration via HITL storyboard update
        shots_payload = [
            {
                "id": s["id"],
                "seq": s["seq"],
                "title": s["title"],
                "visual_prompt": s["visual_prompt"],
                "motion_prompt": s["motion_prompt"],
                "narration": "雪夜降临，圣诞小屋亮起了温暖金光。" if s["seq"] == 1 else s["narration"],
                "duration_sec": 2.5,
            }
            for s in proj["shots"]
        ]
        upd = client.put(
            f"/api/projects/{pid}/storyboard",
            json={"style_bible": proj["style_bible"], "shots": shots_payload},
        )
        assert upd.status_code == 200
        assert upd.json()["shots"][0]["narration"] == "雪夜降临，圣诞小屋亮起了温暖金光。"

        # 2. Approve script -> Stage 2 parallel images (race mode produces 2 candidates per shot)
        assert client.post(f"/api/projects/{pid}/approve-script").status_code == 200
        proj = _wait_for_status(client, pid, {"IMAGES_REVIEW"}, timeout_sec=45.0)
        for s in proj["shots"]:
            assert len(s["images"]) == 2
            assert s["selected_image_id"] is not None
            for img in s["images"]:
                assert Path(img["file_path"]).exists()

        # Test single-shot regenerate + asset selection
        shot1 = proj["shots"][0]
        alt_asset = [img for img in shot1["images"] if img["id"] != shot1["selected_image_id"]][0]
        sel = client.post(
            f"/api/projects/{pid}/shots/{shot1['id']}/select-asset",
            json={"asset_id": alt_asset["id"]},
        )
        assert sel.status_code == 200
        assert sel.json()["shots"][0]["selected_image_id"] == alt_asset["id"]

        regen = client.post(
            f"/api/projects/{pid}/shots/{shot1['id']}/regenerate-image",
            json={"routing_mode": "failover"},
        )
        assert regen.status_code == 200
        assert len(regen.json()["shots"][0]["images"]) == 3

        # 3. Approve images -> Stage 3 parallel FFmpeg zoompan videos
        assert client.post(f"/api/projects/{pid}/approve-images").status_code == 200
        proj = _wait_for_status(client, pid, {"VIDEOS_REVIEW"}, timeout_sec=90.0)
        for s in proj["shots"]:
            assert len(s["videos"]) == 2
            assert s["selected_video_id"] is not None
            sel_vid = next(v for v in s["videos"] if v["id"] == s["selected_video_id"])
            info = _ffprobe_json(Path(sel_vid["file_path"]))
            assert float(info["format"]["duration"]) > 1.5

        # 4. Compose -> Stage 4 FFmpeg xfade + audio mix + subtitle burn-in
        assert client.post(f"/api/projects/{pid}/compose").status_code == 200
        proj = _wait_for_status(client, pid, {"COMPLETED"}, timeout_sec=90.0)

        final_path = Path(proj["final_video_path"])
        srt_path = Path(proj["subtitle_path"])
        assert final_path.exists() and final_path.stat().st_size > 10_000
        assert srt_path.exists() and "雪夜降临" in srt_path.read_text(encoding="utf-8")

        final_info = _ffprobe_json(final_path)
        streams = {s["codec_type"]: s for s in final_info.get("streams", [])}
        assert "video" in streams and streams["video"]["codec_name"] == "h264"
        assert streams["video"]["width"] == 1280 and streams["video"]["height"] == 720
        assert "audio" in streams and streams["audio"]["codec_name"] == "aac"
        assert float(final_info["format"]["duration"]) > 5.0

        # Artifact endpoint serves final.mp4
        art_resp = client.get(proj["final_video_url"])
        assert art_resp.status_code == 200
        assert len(art_resp.content) == final_path.stat().st_size


def test_resolve_binary_finds_ffmpeg() -> None:
    from app.config import resolve_binary

    ff = resolve_binary("ffmpeg")
    fp = resolve_binary("ffprobe")
    assert Path(ff).exists(), f"ffmpeg not found: {ff}"
    assert Path(fp).exists(), f"ffprobe not found: {fp}"


def test_env_settings_read_write_and_hot_reload(tmp_path: Path, monkeypatch) -> None:
    import app.config as cfg

    fake_env = tmp_path / ".env"
    fake_env.write_text("STUDIO_PORT=8765\nDEEPSEEK_API_KEY=\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "ENV_PATH", fake_env)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    app = create_app(db_path=tmp_path / "env_test.db", artifacts_dir=tmp_path / "env_artifacts")
    with TestClient(app) as client:
        g1 = client.get("/api/settings/env")
        assert g1.status_code == 200
        ds_before = next(f for f in g1.json()["fields"] if f["key"] == "DEEPSEEK_API_KEY")
        assert ds_before["is_set"] is False

        p1 = client.put(
            "/api/settings/env",
            json={"values": {"DEEPSEEK_API_KEY": "sk-test-1234567890abcd"}},
        )
        assert p1.status_code == 200
        body = p1.json()
        ds_after = next(f for f in body["settings"]["fields"] if f["key"] == "DEEPSEEK_API_KEY")
        assert ds_after["is_set"] is True
        assert ds_after["masked_value"] == "sk-t...abcd"
        assert "DEEPSEEK_API_KEY=sk-test-1234567890abcd" in fake_env.read_text(encoding="utf-8")

        llm_list = body["providers"]["capabilities"]["llm"]
        ds_prov = next(p for p in llm_list if p["name"] == "deepseek")
        assert ds_prov["configured"] is True

        # Clear key and verify hot reload disables it
        p2 = client.put(
            "/api/settings/env",
            json={"values": {}, "clear_keys": ["DEEPSEEK_API_KEY"]},
        )
        assert p2.status_code == 200
        llm_list2 = p2.json()["providers"]["capabilities"]["llm"]
        ds_prov2 = next(p for p in llm_list2 if p["name"] == "deepseek")
        assert ds_prov2["configured"] is False

