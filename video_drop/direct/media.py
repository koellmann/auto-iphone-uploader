"""Read a video's real format, say why a platform would refuse it, and make Instagram's copy.

The original is only ever read. ``VIDEO_DROP_FFMPEG`` and ``VIDEO_DROP_FFPROBE`` name other
programs than the ``ffmpeg`` and ``ffprobe`` on PATH.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .provider import Stopped

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
IN_BACKGROUND = NO_WINDOW | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
SHORT_SECONDS = 180

# Instagram's published Reel limits.
IG_BYTES = 300 * 1000 * 1000
IG_BITRATE = 25_000_000
IG_WIDTH = 1920
IG_SECONDS = (3, 15 * 60)
IG_FPS = (23, 60)
IG_AUDIO_RATE = 48_000
# A too-wide video is brought to the size Instagram plays, so the 25 Mbps go to pixels people see.
IG_LANDSCAPE_WIDTH, IG_PORTRAIT_WIDTH = 1920, 1080


def program(name: str) -> str:
    return os.environ.get(f"VIDEO_DROP_{name.upper()}") or name


def _run(command: list[str], flags: int = NO_WINDOW) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, creationflags=flags)
    except OSError as exc:
        raise Stopped(f"{command[0]} is missing; install FFmpeg and add it to PATH") from exc


@dataclass(frozen=True)
class Video:
    container: str
    codec: str
    pixels: str
    width: int
    height: int
    fps: float
    seconds: float
    bitrate: int
    size: int
    interlaced: bool
    transfer: str
    primaries: str
    space: str
    audio: str
    audio_rate: int
    audio_channels: int
    fast_start: bool
    edit_list: bool

    @property
    def short(self) -> bool:
        """YouTube's own rule: square or upright, three minutes at most. No hashtag is needed."""
        return self.height >= self.width and self.seconds <= SHORT_SECONDS


def _boxes(path: Path) -> tuple[bool, bool]:
    """(the index comes before the picture data, the file has edit lists), from the MP4 boxes."""
    order, edits = [], False
    with path.open("rb") as file:
        end = file.seek(0, 2)
        at = 0
        while at + 8 <= end:
            file.seek(at)
            size, kind = struct.unpack(">I4s", file.read(8))
            head = 8
            if size == 1:
                size, head = struct.unpack(">Q", file.read(8))[0], 16
            size = size or end - at
            if size < head:
                break
            order.append(kind)
            if kind == b"moov":
                edits = b"elst" in file.read(size - head)
            at += size
    return (b"moov" in order and b"mdat" in order and order.index(b"moov") < order.index(b"mdat"), edits)


def probe(path: Path) -> Video:
    done = _run([program("ffprobe"), "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)])
    data = json.loads(done.stdout or b"{}")
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if done.returncode or video is None:
        raise Stopped(f"{path.name} is not a readable video")
    audio = next((s for s in data["streams"] if s.get("codec_type") == "audio"), {})
    turned = any(abs(int(side.get("rotation", 0))) % 180 == 90 for side in video.get("side_data_list", []))
    width, height = int(video["width"]), int(video["height"])
    seconds = float(data["format"].get("duration") or video.get("duration") or 0)
    size = path.stat().st_size
    rate = video.get("avg_frame_rate", "0/0")
    fps = float(Fraction(rate)) if not rate.endswith("/0") else 0.0
    mp4 = "mp4" in data["format"].get("format_name", "")
    fast_start, edit_list = _boxes(path) if mp4 else (False, False)
    return Video(
        container="mp4" if mp4 else data["format"].get("format_name", "unknown"),
        codec=video.get("codec_name", ""), pixels=video.get("pix_fmt", ""),
        width=height if turned else width, height=width if turned else height, fps=fps, seconds=seconds,
        bitrate=int(video.get("bit_rate") or (size * 8 / seconds if seconds else 0)), size=size,
        interlaced=video.get("field_order", "progressive") not in ("progressive", "unknown"),
        transfer=video.get("color_transfer", ""), primaries=video.get("color_primaries", ""),
        space=video.get("color_space", ""), audio=audio.get("codec_name", ""),
        audio_rate=int(audio.get("sample_rate") or 0), audio_channels=int(audio.get("channels") or 0),
        fast_start=fast_start, edit_list=edit_list)


def instagram_refusal(video: Video) -> str | None:
    """What no copy can fix without changing the video itself."""
    low, high = IG_SECONDS
    if not low <= video.seconds <= high:
        return f"Instagram takes Reels from {low} seconds to {high // 60} minutes; this one is {video.seconds:.1f} seconds"
    return None


def instagram_changes(video: Video) -> tuple[list[str], list[str], list[str]]:
    """Why the original does not fit Instagram: (picture, sound, packaging) reasons."""
    picture, sound, packaging = [], [], []
    if video.codec not in ("h264", "hevc"):
        picture.append(f"video codec {video.codec}, not H.264 or HEVC")
    if "420" not in video.pixels:
        picture.append(f"color sampling {video.pixels}, not 4:2:0")
    if video.interlaced:
        picture.append("interlaced")
    if video.width > IG_WIDTH:
        picture.append(f"{video.width} pixels wide, over {IG_WIDTH}")
    if not IG_FPS[0] <= round(video.fps, 2) <= IG_FPS[1]:
        picture.append(f"{video.fps:.2f} frames a second, outside {IG_FPS[0]} to {IG_FPS[1]}")
    if video.bitrate > IG_BITRATE:
        picture.append(f"{video.bitrate / 1e6:.0f} Mbps, over {IG_BITRATE // 1_000_000}")
    if video.size > IG_BYTES:
        picture.append(f"{video.size / 1e6:.0f} MB, over {IG_BYTES // 1_000_000}")
    if video.audio and video.audio != "aac":
        sound.append(f"sound is {video.audio}, not AAC")
    if video.audio_rate > IG_AUDIO_RATE:
        sound.append(f"sound at {video.audio_rate} Hz, over {IG_AUDIO_RATE}")
    if video.audio_channels > 2:
        sound.append(f"{video.audio_channels} sound channels, over 2")
    if video.container != "mp4":
        packaging.append("not an MP4 or MOV file")
    elif not video.fast_start:
        packaging.append("the index is at the end of the file")
    if video.edit_list:
        packaging.append("the file has edit lists")
    return picture, sound, packaging


def _picture_options(video: Video, audio_bits: int) -> list[str]:
    filters = []
    if video.interlaced:
        filters.append("bwdif=mode=send_frame")
    if not IG_FPS[0] <= round(video.fps, 2) <= IG_FPS[1]:
        filters.append(f"fps={30 if video.fps < IG_FPS[0] else 60}")
    if video.width > IG_WIDTH:
        width = IG_LANDSCAPE_WIDTH if video.width > video.height else IG_PORTRAIT_WIDTH
        filters.append(f"scale={width}:-2:flags=lanczos")
    else:
        filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    # Room for the packaging and for the rate control's small overshoot.
    cap = int(min(IG_BITRATE * 0.95, IG_BYTES * 8 * 0.95 / video.seconds - audio_bits))
    color = [part for flag, value in (("-color_primaries", video.primaries), ("-color_trc", video.transfer),
                                      ("-colorspace", video.space))
             if value and value != "unknown" for part in (flag, value)]
    if "10" in video.pixels:
        return ["-vf", ",".join(filters), "-c:v", "libx265", "-preset", "medium", "-crf", "16", "-tag:v", "hvc1",
                "-pix_fmt", "yuv420p10le", "-x265-params",
                f"log-level=error:open-gop=0:vbv-maxrate={cap // 1000}:vbv-bufsize={cap // 1000}", *color]
    return ["-vf", ",".join(filters), "-c:v", "libx264", "-preset", "slow", "-crf", "14", "-pix_fmt", "yuv420p",
            "-maxrate", str(cap), "-bufsize", str(cap), "-flags", "+cgop", *color]


def instagram_file(source: Path, target: Path) -> tuple[Path, list[str]]:
    """The file to send and why it is not the original (empty when it is).

    Picture and sound are copied untouched when only the packaging is wrong.
    """
    video = probe(source)
    if refusal := instagram_refusal(video):
        raise Stopped(refusal)
    picture, sound, packaging = instagram_changes(video)
    reasons = [*picture, *sound, *packaging]
    if not reasons:
        return source, []
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part.mp4")
    audio_bits = 256_000 if video.audio else 0
    command = [program("ffmpeg"), "-v", "error", "-nostdin", "-y", "-i", str(source),
               "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1",
               *(_picture_options(video, audio_bits) if picture else ["-c:v", "copy"]),
               *(["-c:a", "aac", "-b:a", str(audio_bits), "-ar", str(min(video.audio_rate, IG_AUDIO_RATE)),
                  "-ac", str(min(video.audio_channels, 2))] if sound else ["-c:a", "copy"]),
               *(["-tag:v", "hvc1"] if not picture and video.codec == "hevc" else []),
               "-use_editlist", "0", "-movflags", "+faststart", str(part)]
    done = _run(command, IN_BACKGROUND)
    if done.returncode:
        part.unlink(missing_ok=True)
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise Stopped(f"The Instagram copy could not be made: {(detail or ['ffmpeg stopped'])[-1][:200]}")
    made = probe(part)
    left = [reason for group in instagram_changes(made) for reason in group]
    if made.transfer != video.transfer:
        left.append(f"its color changed from {video.transfer or 'untagged'} to {made.transfer or 'untagged'}")
    if instagram_refusal(made) or abs(made.seconds - video.seconds) > 0.5 or left:
        part.unlink(missing_ok=True)
        raise Stopped(f"The Instagram copy still does not fit: {'; '.join(left) or 'its length changed'}")
    os.replace(part, target)
    return target, reasons


def first_frame(source: Path) -> bytes:
    done = _run([program("ffmpeg"), "-v", "error", "-nostdin", "-i", str(source), "-frames:v", "1",
                 "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "2", "-"])
    if done.returncode or not done.stdout:
        raise Stopped("The first frame could not be read")
    return done.stdout
