from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import ARTIFACTS_DIR, DB_PATH


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str = "") -> str:
    short = uuid.uuid4().hex[:12]
    return f"{prefix}_{short}" if prefix else short


def file_to_url(file_path: str | None, artifacts_dir: Path = ARTIFACTS_DIR) -> str | None:
    if not file_path:
        return None
    try:
        rel = Path(file_path).resolve().relative_to(artifacts_dir.resolve())
        return "/artifacts/" + rel.as_posix()
    except ValueError:
        return None


class StudioDB:
    """Thread-safe SQLite storage for projects, shots, assets, and orchestration event logs."""

    def __init__(self, db_path: Path = DB_PATH, artifacts_dir: Path = ARTIFACTS_DIR) -> None:
        self.db_path = Path(db_path)
        self.artifacts_dir = Path(artifacts_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    shot_count INTEGER NOT NULL DEFAULT 4,
                    aspect_ratio TEXT NOT NULL DEFAULT '16:9',
                    style_preset TEXT NOT NULL,
                    routing_mode TEXT NOT NULL DEFAULT 'failover',
                    options_json TEXT NOT NULL,
                    style_bible_json TEXT,
                    status TEXT NOT NULL DEFAULT 'DRAFT',
                    final_video_path TEXT,
                    subtitle_path TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS shots (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    visual_prompt TEXT NOT NULL,
                    motion_prompt TEXT NOT NULL,
                    narration TEXT NOT NULL DEFAULT '',
                    duration_sec REAL NOT NULL DEFAULT 4.0,
                    selected_image_id TEXT,
                    selected_video_id TEXT,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    error_message TEXT,
                    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS assets (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    shot_id TEXT,
                    kind TEXT NOT NULL,
                    provider_name TEXT NOT NULL,
                    model_name TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    url_path TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
                    FOREIGN KEY (shot_id) REFERENCES shots(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS event_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT NOT NULL,
                    shot_id TEXT,
                    stage TEXT NOT NULL,
                    level TEXT NOT NULL DEFAULT 'info',
                    provider_name TEXT,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_shots_project ON shots(project_id, seq);
                CREATE INDEX IF NOT EXISTS idx_assets_project ON assets(project_id, shot_id, kind);
                CREATE INDEX IF NOT EXISTS idx_logs_project ON event_logs(project_id, id);
                """
            )

    def create_project(
        self,
        *,
        title: str,
        topic: str,
        shot_count: int,
        aspect_ratio: str,
        style_preset: str,
        routing_mode: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        pid = new_id("prj")
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    id, title, topic, shot_count, aspect_ratio, style_preset,
                    routing_mode, options_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?)
                """,
                (
                    pid,
                    title,
                    topic,
                    shot_count,
                    aspect_ratio,
                    style_preset,
                    routing_mode,
                    json.dumps(options, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_project_row(pid)  # type: ignore[return-value]

    def list_projects(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["final_video_url"] = file_to_url(item.get("final_video_path"), self.artifacts_dir)
            result.append(item)
        return result

    def get_project_row(self, project_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row) if row else None

    def update_project(self, project_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now()
        cols = ", ".join(f"{k} = ?" for k in fields.keys())
        vals = list(fields.values()) + [project_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE projects SET {cols} WHERE id = ?", vals)

    def delete_project(self, project_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            return cur.rowcount > 0

    def replace_shots(self, project_id: str, shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            existing_rows = conn.execute(
                "SELECT * FROM shots WHERE project_id = ?", (project_id,)
            ).fetchall()
            existing_by_id = {r["id"]: dict(r) for r in existing_rows}

            kept_ids: set[str] = set()
            for item in shots:
                sid = item.get("id")
                if sid and sid in existing_by_id:
                    kept_ids.add(sid)
                    conn.execute(
                        """
                        UPDATE shots
                        SET seq = ?, title = ?, visual_prompt = ?, motion_prompt = ?,
                            narration = ?, duration_sec = ?
                        WHERE id = ? AND project_id = ?
                        """,
                        (
                            int(item["seq"]),
                            item["title"],
                            item["visual_prompt"],
                            item["motion_prompt"],
                            item.get("narration", ""),
                            float(item.get("duration_sec", 4.0)),
                            sid,
                            project_id,
                        ),
                    )
                else:
                    new_sid = new_id("sht")
                    kept_ids.add(new_sid)
                    conn.execute(
                        """
                        INSERT INTO shots (
                            id, project_id, seq, title, visual_prompt, motion_prompt,
                            narration, duration_sec, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
                        """,
                        (
                            new_sid,
                            project_id,
                            int(item["seq"]),
                            item["title"],
                            item["visual_prompt"],
                            item["motion_prompt"],
                            item.get("narration", ""),
                            float(item.get("duration_sec", 4.0)),
                        ),
                    )

            for old_id in set(existing_by_id.keys()) - kept_ids:
                conn.execute("DELETE FROM shots WHERE id = ? AND project_id = ?", (old_id, project_id))

            conn.execute(
                "UPDATE projects SET shot_count = ?, updated_at = ? WHERE id = ?",
                (len(shots), utc_now(), project_id),
            )
        return self.get_shots(project_id)

    def get_shots(self, project_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM shots WHERE project_id = ? ORDER BY seq ASC", (project_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_shot(self, shot_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM shots WHERE id = ?", (shot_id,)).fetchone()
        return dict(row) if row else None

    def update_shot(self, shot_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields.keys())
        vals = list(fields.values()) + [shot_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE shots SET {cols} WHERE id = ?", vals)

    def add_asset(
        self,
        *,
        project_id: str,
        shot_id: str | None,
        kind: str,
        provider_name: str,
        model_name: str,
        file_path: str,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        aid = new_id("ast")
        now = utc_now()
        url_path = file_to_url(file_path, self.artifacts_dir) or ""
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO assets (
                    id, project_id, shot_id, kind, provider_name, model_name,
                    file_path, url_path, meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    project_id,
                    shot_id,
                    kind,
                    provider_name,
                    model_name,
                    file_path,
                    url_path,
                    meta_json,
                    now,
                ),
            )
        return {
            "id": aid,
            "project_id": project_id,
            "shot_id": shot_id,
            "kind": kind,
            "provider_name": provider_name,
            "model_name": model_name,
            "file_path": file_path,
            "url_path": url_path,
            "meta": meta or {},
            "created_at": now,
        }

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["meta"] = json.loads(d.pop("meta_json") or "{}")
        return d

    def get_assets_for_project(self, project_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM assets WHERE project_id = ? ORDER BY created_at DESC",
                (project_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["meta"] = json.loads(d.pop("meta_json") or "{}")
            out.append(d)
        return out

    def log_event(
        self,
        *,
        project_id: str,
        stage: str,
        message: str,
        level: str = "info",
        shot_id: str | None = None,
        provider_name: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO event_logs (project_id, shot_id, stage, level, provider_name, message, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (project_id, shot_id, stage, level, provider_name, message, now),
            )
            log_id = int(cur.lastrowid)
        return {
            "id": log_id,
            "project_id": project_id,
            "shot_id": shot_id,
            "stage": stage,
            "level": level,
            "provider_name": provider_name,
            "message": message,
            "created_at": now,
        }

    def get_logs(self, project_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM event_logs
                WHERE project_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (project_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_project_detail(self, project_id: str) -> dict[str, Any] | None:
        proj = self.get_project_row(project_id)
        if not proj:
            return None

        shots = self.get_shots(project_id)
        assets = self.get_assets_for_project(project_id)
        logs = self.get_logs(project_id, limit=250)

        by_shot: dict[str, dict[str, list[dict[str, Any]]]] = {}
        project_assets: list[dict[str, Any]] = []
        for asset in assets:
            sid = asset.get("shot_id")
            if sid:
                bucket = by_shot.setdefault(sid, {"image": [], "video": [], "audio": []})
                if asset["kind"] in bucket:
                    bucket[asset["kind"]].append(asset)
            else:
                project_assets.append(asset)

        for shot in shots:
            bucket = by_shot.get(shot["id"], {"image": [], "video": [], "audio": []})
            shot["images"] = bucket["image"]
            shot["videos"] = bucket["video"]
            shot["audios"] = bucket["audio"]

        return {
            "id": proj["id"],
            "title": proj["title"],
            "topic": proj["topic"],
            "shot_count": proj["shot_count"],
            "aspect_ratio": proj["aspect_ratio"],
            "style_preset": proj["style_preset"],
            "routing_mode": proj["routing_mode"],
            "status": proj["status"],
            "options": json.loads(proj["options_json"] or "{}"),
            "style_bible": json.loads(proj["style_bible_json"]) if proj["style_bible_json"] else None,
            "final_video_path": proj["final_video_path"],
            "final_video_url": file_to_url(proj["final_video_path"], self.artifacts_dir),
            "subtitle_path": proj["subtitle_path"],
            "subtitle_url": file_to_url(proj["subtitle_path"], self.artifacts_dir),
            "error_message": proj["error_message"],
            "created_at": proj["created_at"],
            "updated_at": proj["updated_at"],
            "shots": shots,
            "project_assets": project_assets,
            "logs": logs,
        }
