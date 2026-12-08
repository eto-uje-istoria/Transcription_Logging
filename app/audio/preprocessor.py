"""Convert one audio stream into synchronized canonical and enhanced WAVs."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

import imageio_ffmpeg
import soundfile as sf

from app.core.config import Settings
from app.core.exceptions import AudioProcessingError
from app.domain.models import AudioArtifacts
from app.storage.media import MEDIA_FORMATS

logger = logging.getLogger(__name__)


class AudioPreprocessor:
    """Decode any FFmpeg-supported input and create duration-preserving WAVs."""

    def __init__(self, settings: Settings):
        """Bind FFmpeg paths and media processing budgets."""
        self.settings = settings

    def preprocess(
        self,
        source: Path,
        work_dir: Path,
        *,
        enable_denoise: bool,
    ) -> AudioArtifacts:
        """Write aligned 16 kHz mono PCM files for diarization and STT."""
        work_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg = self._resolve_ffmpeg()

        canonical = work_dir / "canonical_16k_mono.wav"
        enhanced = work_dir / "stt_enhanced_16k_mono.wav"

        self._run_ffmpeg(ffmpeg, source, canonical, filters=None)

        if enable_denoise:
            filters = "highpass=f=80,lowpass=f=7600,afftdn=nf=-25:tn=1,dynaudnorm=f=150:g=12:p=0.9"
            try:
                self._run_ffmpeg(ffmpeg, canonical, enhanced, filters=filters)
            except AudioProcessingError:
                logger.warning("Denoise failed; using canonical audio")
                shutil.copy2(canonical, enhanced)
        else:
            shutil.copy2(canonical, enhanced)

        canonical_info = sf.info(canonical)
        enhanced_info = sf.info(enhanced)
        canonical_duration = canonical_info.frames / canonical_info.samplerate
        enhanced_duration = enhanced_info.frames / enhanced_info.samplerate

        if not 0 < canonical_duration <= self.settings.max_audio_duration_seconds:
            raise AudioProcessingError("Decoded audio duration is outside the configured limit")
        if abs(canonical_duration - enhanced_duration) > 0.10:
            raise AudioProcessingError(
                "Preprocessing changed audio duration: "
                f"canonical={canonical_duration:.3f}s, "
                f"enhanced={enhanced_duration:.3f}s"
            )

        return AudioArtifacts(
            canonical_path=canonical,
            enhanced_path=enhanced,
            duration=canonical_duration,
            sample_rate=canonical_info.samplerate,
        )

    def _resolve_ffmpeg(self) -> str:
        configured = (self.settings.ffmpeg_path or os.getenv("FFMPEG_PATH", "")).strip()
        if configured:
            path = Path(configured).expanduser().resolve()
            if not path.is_file():
                raise AudioProcessingError("Configured FFmpeg binary is unavailable")
            return str(path)
        return shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()

    def _run_ffmpeg(
        self,
        ffmpeg: str,
        source: Path,
        destination: Path,
        *,
        filters: str | None,
    ) -> None:
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            MEDIA_FORMATS,
            "-i",
            str(source),
            "-map",
            "0:a:0",
            "-vn",
            "-t",
            str(self.settings.max_audio_duration_seconds + 1),
            "-ac",
            "1",
            "-ar",
            "16000",
        ]
        if filters:
            command += ["-af", filters]
        command += ["-c:a", "pcm_s16le", str(destination)]

        try:
            subprocess.run(
                command,
                capture_output=True,
                check=True,
                timeout=self.settings.media_timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise AudioProcessingError("FFmpeg exceeded the media processing timeout") from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise AudioProcessingError(
                "FFmpeg could not decode or process the audio stream"
            ) from exc
