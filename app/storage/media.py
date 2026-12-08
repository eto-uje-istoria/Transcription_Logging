"""Constrain FFmpeg probing to self-contained local media containers."""

import json
import math
import subprocess
from pathlib import Path

from app.core.config import Settings
from app.core.exceptions import AudioProcessingError

# Exclude playlist and script demuxers that can fetch extra resources named by the upload.
MEDIA_FORMATS = (
    "aac,ac3,aiff,alac,amr,ape,asf,au,avi,caf,dts,eac3,flac,flv,matroska,webm,mov,mp4,"
    "m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,oma,rm,sox,tak,tta,wav,wv"
)


def probe_audio(path: Path, settings: Settings) -> tuple[str, float]:
    """Return a verified stream container and duration in seconds.

    Raises:
        AudioProcessingError: If media is malformed, exceeds the duration limit, or has no audio.
        RuntimeError: If the configured ffprobe binary is unavailable.
    """
    try:
        result = subprocess.run(
            [
                settings.ffprobe_path,
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                MEDIA_FORMATS,
                "-select_streams",
                "a:0",
                "-show_entries",
                "format=format_name,duration:stream=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            check=True,
            timeout=min(settings.media_timeout_seconds, 60),
        )
    except FileNotFoundError as exc:
        raise RuntimeError("FFprobe is unavailable") from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise AudioProcessingError("Unsupported or damaged audio container") from exc

    try:
        response = json.loads(result.stdout)
        stream = response["streams"][0]
        format_info = response["format"]
        duration_value = stream.get("duration") or format_info["duration"]
        duration = float(duration_value)
        container = format_info["format_name"].split(",")[0]
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise AudioProcessingError("Audio stream or duration is unavailable") from exc

    if not math.isfinite(duration) or not 0 < duration <= settings.max_audio_duration_seconds:
        raise AudioProcessingError("Audio duration is outside the configured limit")
    return container, duration
