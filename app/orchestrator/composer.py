from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

from app.config import resolve_binary, subprocess_kwargs
from app.providers.base import ProviderError
from app.providers.tts import generate_ambient_bgm


@dataclass
class ShotClipInput:
    seq: int
    video_path: Path
    narration: str
    tts_path: Path | None = None


@dataclass
class ComposeResult:
    final_video_path: Path
    subtitle_path: Path
    duration_sec: float
    width: int
    height: int
    transition_sec: float


async def _run_cmd(cmd: list[str], cwd: Path | None = None, err_label: str = "FFmpeg") -> str:
    resolved = [resolve_binary(cmd[0]) if cmd and cmd[0] in ("ffmpeg", "ffprobe") else cmd[0], *cmd[1:]]
    proc = await asyncio.create_subprocess_exec(
        *resolved,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **subprocess_kwargs(),
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="ignore")[-800:]
        raise ProviderError(f"{err_label} 执行失败 (code {proc.returncode}): {err}")
    return stdout.decode("utf-8", errors="ignore").strip()


async def probe_media_info(media_path: Path) -> dict[str, object]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,codec_name,width,height",
        "-of",
        "json",
        str(media_path),
    ]
    raw = await _run_cmd(cmd, err_label="ffprobe")
    return json.loads(raw or "{}")


async def probe_duration(media_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    out = await _run_cmd(cmd, err_label="ffprobe duration")
    try:
        return max(0.1, float(out.strip()))
    except ValueError as exc:
        raise ProviderError(f"无法解析媒体时长 ({media_path}): {out}") from exc


def _fmt_srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(entries: list[tuple[float, float, str]], srt_path: Path) -> Path:
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    idx = 1
    for start, end, text in entries:
        clean = (text or "").strip()
        if not clean:
            continue
        blocks.append(f"{idx}\n{_fmt_srt_time(start)} --> {_fmt_srt_time(end)}\n{clean}\n")
        idx += 1
    srt_path.write_text("\n".join(blocks), encoding="utf-8")
    return srt_path


async def compose_final_video(
    *,
    clips: list[ShotClipInput],
    project_dir: Path,
    aspect_ratio: str = "16:9",
    enable_bgm: bool = True,
    burn_subtitles: bool = True,
    transition_sec: float = 0.4,
) -> ComposeResult:
    if not clips:
        raise ProviderError("没有可用于合成的分镜视频片段")

    work_dir = project_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    w, h = (720, 1280) if aspect_ratio == "9:16" else (1280, 720)
    fps = 24

    # 1. Normalize all clips to identical codec/size/fps/sar/pix_fmt for rock-solid xfade
    norm_paths: list[Path] = []
    durations: list[float] = []
    for clip in clips:
        norm_path = work_dir / f"norm_{clip.seq:02d}.mp4"
        vf = (
            f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1,fps={fps},format=yuv420p"
        )
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(clip.video_path),
                "-an",
                "-vf",
                vf,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "21",
                str(norm_path),
            ],
            err_label=f"归一化镜头 {clip.seq}",
        )
        norm_paths.append(norm_path)
        durations.append(await probe_duration(norm_path))

    # 2. Compute safe xfade transition duration & cumulative timeline offsets
    if len(norm_paths) == 1:
        xfade_d = 0.0
    else:
        min_dur = min(durations)
        xfade_d = max(0.1, min(transition_sec, min_dur / 3.0))

    start_times: list[float] = []
    cursor = 0.0
    for idx, dur in enumerate(durations):
        start_times.append(cursor)
        if idx < len(durations) - 1:
            cursor += dur - xfade_d
        else:
            cursor += dur
    total_duration = max(0.5, cursor)

    # 3. Write UTF-8 SRT aligned to post-xfade timeline
    srt_entries: list[tuple[float, float, str]] = []
    for idx, clip in enumerate(clips):
        st = start_times[idx] + (0.12 if idx > 0 else 0.05)
        en = start_times[idx] + durations[idx] - (xfade_d * 0.6 if idx < len(clips) - 1 else 0.05)
        if en <= st:
            en = st + 0.5
        srt_entries.append((st, en, clip.narration))
    subtitle_path = write_srt(srt_entries, project_dir / "subtitles.srt")

    # 4. Stitch video stream via xfade (or copy single clip)
    stitched_video = work_dir / "stitched_video.mp4"
    if len(norm_paths) == 1:
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(norm_paths[0]),
                "-c:v",
                "copy",
                str(stitched_video),
            ],
            err_label="单镜复制",
        )
    else:
        inputs: list[str] = []
        for p in norm_paths:
            inputs.extend(["-i", str(p)])
        fc_parts: list[str] = []
        prev_label = "0:v"
        running_dur = durations[0]
        for i in range(1, len(norm_paths)):
            offset = max(0.05, running_dur - xfade_d)
            out_label = f"v{i}"
            fc_parts.append(
                f"[{prev_label}][{i}:v]xfade=transition=fade:duration={xfade_d:.3f}:offset={offset:.3f}[{out_label}]"
            )
            prev_label = out_label
            running_dur = offset + durations[i]
        filter_complex = ";".join(fc_parts)
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                *inputs,
                "-filter_complex",
                filter_complex,
                "-map",
                f"[{prev_label}]",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "21",
                "-pix_fmt",
                "yuv420p",
                str(stitched_video),
            ],
            err_label="xfade 转场拼接",
        )

    # 5. Prepare unified audio track (TTS aligned + optional ambient BGM + silent fallback)
    audio_path = work_dir / "mixed_audio.m4a"
    audio_inputs: list[str] = []
    audio_labels: list[str] = []
    audio_filters: list[str] = []

    if enable_bgm:
        bgm_path = work_dir / "bgm.m4a"
        await generate_ambient_bgm(bgm_path, total_duration)
        in_idx = len(audio_inputs) // 2
        audio_inputs.extend(["-i", str(bgm_path)])
        audio_filters.append(f"[{in_idx}:a]volume=0.35,aresample=44100[abgm]")
        audio_labels.append("[abgm]")

    for idx, clip in enumerate(clips):
        if clip.tts_path and clip.tts_path.exists():
            in_idx = len(audio_inputs) // 2
            audio_inputs.extend(["-i", str(clip.tts_path)])
            delay_ms = max(0, int(round(start_times[idx] * 1000)))
            lbl = f"atts{idx}"
            audio_filters.append(
                f"[{in_idx}:a]aresample=44100,adelay={delay_ms}|{delay_ms},volume=1.0[{lbl}]"
            )
            audio_labels.append(f"[{lbl}]")

    if not audio_labels:
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=44100:cl=stereo",
                "-t",
                f"{total_duration:.2f}",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                str(audio_path),
            ],
            err_label="静音音轨生成",
        )
    elif len(audio_labels) == 1:
        audio_filters.append(f"{audio_labels[0]}apad=whole_dur={total_duration:.2f}[aout]")
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                *audio_inputs,
                "-filter_complex",
                ";".join(audio_filters),
                "-map",
                "[aout]",
                "-t",
                f"{total_duration:.2f}",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                str(audio_path),
            ],
            err_label="音轨标准化",
        )
    else:
        mix_in = "".join(audio_labels)
        audio_filters.append(
            f"{mix_in}amix=inputs={len(audio_labels)}:duration=longest:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95,apad=whole_dur={total_duration:.2f}[aout]"
        )
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                *audio_inputs,
                "-filter_complex",
                ";".join(audio_filters),
                "-map",
                "[aout]",
                "-t",
                f"{total_duration:.2f}",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                str(audio_path),
            ],
            err_label="多轨音频混音",
        )

    # 6. Final mux (+ relative-path subtitle burn-in to dodge Windows drive-colon escaping)
    final_path = project_dir / "final.mp4"
    has_srt_text = bool(subtitle_path.read_text(encoding="utf-8").strip())
    if burn_subtitles and has_srt_text:
        vf_sub = (
            "subtitles=subtitles.srt:force_style="
            "'FontName=Microsoft YaHei,FontSize=20,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BorderStyle=1,Outline=2,MarginV=28'"
        )
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(stitched_video),
                "-i",
                str(audio_path),
                "-vf",
                vf_sub,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "21",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                "-movflags",
                "+faststart",
                "final.mp4",
            ],
            cwd=project_dir,
            err_label="字幕烧录与成片封装",
        )
    else:
        await _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(stitched_video),
                "-i",
                str(audio_path),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                "-movflags",
                "+faststart",
                str(final_path),
            ],
            err_label="成片封装",
        )

    if not final_path.exists() or final_path.stat().st_size == 0:
        raise ProviderError("成片文件 final.mp4 未生成或为空")

    actual_dur = await probe_duration(final_path)
    return ComposeResult(
        final_video_path=final_path,
        subtitle_path=subtitle_path,
        duration_sec=actual_dur,
        width=w,
        height=h,
        transition_sec=xfade_d,
    )
