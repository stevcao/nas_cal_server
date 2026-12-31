"""FFmpeg media preparation with reusable frame checkpoints."""

import json
import logging
import math
import re
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageOps

MAX_FRAMES = 240
MAX_EDGE = 640
IMAGE_RESERVE = 8 * 1024 ** 2
VIDEO_RESERVE = 256 * 1024 ** 2
PROXY_RESERVE = 1024 ** 3
PROXY_MAX_DURATION_MS = 3_600_000
INPUT_FORMATS = "mov,matroska,avi,mpegts,mpeg,mpegvideo,asf,flv,ogg,mxf,ivf,rm"
INPUT_OPTIONS = ["-protocol_whitelist", "file,pipe", "-format_whitelist", INPUT_FORMATS]
LOG = logging.getLogger(__name__)


class UnsupportedMedia(ValueError):
    pass


def command(args, timeout=180):
    try:
        return subprocess.run(args, capture_output=True, text=True, check=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.CalledProcessError as exc:
        raise UnsupportedMedia(exc.stderr.strip()[-1100:] or "Media tool failed") from exc


def probe(source):
    result = command(["ffprobe", "-v", "error", *INPUT_OPTIONS, "-show_format", "-show_streams",
                      "-of", "json", str(source)])
    raw = json.loads(result.stdout)
    video = next((s for s in raw.get("streams", []) if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if not video:
        raise UnsupportedMedia("No video or image stream found")
    duration = video.get("duration", raw.get("format", {}).get("duration"))
    if duration in (None, "N/A"):
        duration = raw.get("format", {}).get("duration")
    duration = float(duration) if duration not in (None, "N/A") else 0
    if not math.isfinite(duration):
        duration = 0
    return {
        "codec": video.get("codec_name"),
        "width": video.get("width"),
        "height": video.get("height"),
        "duration_ms": max(0, round(duration * 1000)),
        "stream_index": video["index"],
    }


def image_frame(source, directory):
    output = directory / "image.jpg"
    try:
        with Image.open(source) as image:
            corrected = ImageOps.exif_transpose(image)
            metadata = {"width": corrected.width, "height": corrected.height, "format": image.format}
            if not output.is_file():
                corrected.thumbnail((MAX_EDGE, MAX_EDGE))
                temporary = output.with_suffix(".tmp")
                corrected.convert("RGB").save(temporary, "JPEG", quality=85)
                temporary.replace(output)
    except (Image.DecompressionBombError, OSError) as exc:
        raise UnsupportedMedia(str(exc)) from exc
    return metadata, [(0, output)]


def extract_segment(source, stream_index, start, end, interval, limit, target, hardware):
    scratch = target.with_name(target.name + ".tmp")
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir()
    selection = f"select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,{interval})+gt(scene\\,0.35)"
    filters = selection + ",scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2,showinfo"
    ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info"]
    arguments = [
        "-ss", str(start), *INPUT_OPTIONS, "-i", str(source), "-t", str(end - start), "-map", f"0:{stream_index}",
        "-an", "-sn", "-vf", filters, "-fps_mode", "vfr", "-frames:v", str(limit),
        "-q:v", "4", "-threads", "1", str(scratch / "%06d.jpg"),
    ]
    try:
        run = command(ffmpeg + (["-hwaccel", "cuda"] if hardware else []) + arguments)
    except UnsupportedMedia:
        if not hardware:
            raise
        LOG.info("CUDA decode failed for segment at %.2fs; retrying with software decode", start)
        for frame in scratch.glob("*.jpg"):
            frame.unlink()
        run = command(ffmpeg + arguments)
    frames = sorted(scratch.glob("*.jpg"))
    timestamps = re.findall(r"Parsed_showinfo[^\n]*?pts_time:\s*(-?[\d.eE+]+)", run.stderr)
    if len(timestamps) < len(frames):
        raise UnsupportedMedia("FFmpeg did not report timestamps for all frames")
    manifest = [
        [round((start + max(0, float(timestamp))) * 1000), frame.name]
        for timestamp, frame in zip(timestamps, frames)
        if round((start + max(0, float(timestamp))) * 1000) < round(end * 1000)
    ]
    (scratch / "frames.json").write_text(json.dumps(manifest))
    scratch.rename(target)


def video_frames(source, directory, metadata, stop, hardware):
    duration = metadata["duration_ms"] / 1000
    if duration <= 0:
        raise UnsupportedMedia("Video duration is unavailable")
    interval = max(2, duration / 120)
    window = interval * 8
    frames = []
    for index in range(math.ceil(duration / window)):
        stop()
        start = index * window
        target = directory / f"segment-{index:03d}"
        if not target.is_dir():
            extract_segment(source, metadata["stream_index"], start, min(start + window, duration),
                            interval, 16, target, hardware)
        manifest = json.loads((target / "frames.json").read_text())
        frames.extend((timestamp, target / name) for timestamp, name in manifest)
    if not frames:
        raise UnsupportedMedia("No frames decoded")
    return frames[:MAX_FRAMES]


def prepare(source, kind, directory, stop, hardware):
    directory.mkdir(exist_ok=True)
    if kind == "image":
        return image_frame(source, directory)
    metadata = probe(source)
    return metadata, video_frames(source, directory, metadata, stop, hardware)


def encode_proxy(source, directory, metadata):
    output = directory / "proxy.mp4"
    if output.is_file():
        return output
    duration = metadata["duration_ms"]
    if not 0 < duration <= PROXY_MAX_DURATION_MS:
        raise UnsupportedMedia("Proxy encoding supports videos up to 60 minutes")
    temporary = directory / "proxy.tmp.mp4"
    command([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-y", *INPUT_OPTIONS, "-i", str(source),
        "-map", f"0:{metadata['stream_index']}", "-map", "0:a:0?", "-sn",
        "-vf", "scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "25", "-maxrate", "1800k", "-bufsize", "3600k",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
        "-fs", str(PROXY_RESERVE * 9 // 10), str(temporary),
    ], timeout=3600)
    if probe(temporary)["duration_ms"] + 1000 < duration:
        temporary.unlink(missing_ok=True)
        raise UnsupportedMedia("Proxy output is shorter than the source")
    temporary.replace(output)
    return output
