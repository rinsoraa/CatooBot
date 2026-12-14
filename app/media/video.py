"""V35-05 片 3 第二步：视频抽帧（可选依赖 imageio-ffmpeg，可降级）。

设计约束（对应「软件内可选下载组件」的产品决策）：

* ffmpeg 是可选组件：``import imageio_ffmpeg`` 失败或二进制缺失时**静默降级为
  无抽帧**，绝不崩、绝不硬依赖系统 ffmpeg、绝不写死 ``ffmpeg``（用
  :func:`ffmpeg_exe` 拿 imageio-ffmpeg 自带的二进制路径）。
* 逐级披露：元信息 → 封面（thumb）→ 抽帧（全片理解）。封面不冒充全片。
* 抽帧只产出 JPEG 字节（喂给现有 vision 链），不落盘、不写用户目录。
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path

_logger = logging.getLogger("CatooBot.Media.Video")


def ffmpeg_exe() -> str | None:
    """Locate the bundled ffmpeg binary via imageio-ffmpeg; ``None`` when absent.

    Never hardcode ``ffmpeg`` or rely on system PATH — that is exactly the
    "optional download component" semantics: when it is not installed, the
    caller degrades instead of crashing.
    """
    try:
        from importlib import import_module

        imageio_ffmpeg = import_module("imageio_ffmpeg")
    except Exception:  # noqa: BLE001 - optional dependency
        return None
    try:
        return str(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:  # noqa: BLE001
        return None


def extract_frames(
    video_bytes: bytes,
    *,
    max_frames: int = 3,
    width: int = 512,
    quality: int = 3,
) -> list[bytes]:
    """Extract up to ``max_frames`` JPEG frames from an in-memory video.

    Silent degradation: ffmpeg unavailable / undecodable input / any failure
    yields ``[]`` — never raises. Frames are returned in timestamp order.
    """
    exe = ffmpeg_exe()
    if not exe:
        _logger.info("[Video] ffmpeg 不可用 — 抽帧降级关闭")
        return []
    if not video_bytes or max_frames <= 0:
        return []

    with tempfile.TemporaryDirectory(prefix="catoobot_video_") as tmp:
        src = Path(tmp) / "input.mp4"
        src.write_bytes(video_bytes)
        out_pattern = str(Path(tmp) / "frame_%03d.jpg")
        cmd = [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-vf",
            f"fps=1,scale={width}:-2",
            "-frames:v",
            str(max_frames),
            "-q:v",
            str(quality),
            "-f",
            "image2",
            out_pattern,
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=60)
        except Exception:  # noqa: BLE001 - subprocess trouble never breaks chat
            return []
        if proc.returncode != 0:
            _logger.info("[Video] 抽帧失败 rc=%s", proc.returncode)
            return []
        frames: list[bytes] = []
        for path in sorted(Path(tmp).glob("frame_*.jpg")):
            frames.append(path.read_bytes())
        return frames[:max_frames]
