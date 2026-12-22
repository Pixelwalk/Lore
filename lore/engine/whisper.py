"""Whisper speech-to-text wrapper using PipeWire/SoX capture and whisper-cli."""

from __future__ import annotations

import logging
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from lore.config import ConfigStore, WHISPER_MODELS_DIR

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WHISPER_CLI_BIN = PROJECT_ROOT / "vendor" / "whisper.cpp" / "build" / "bin" / "whisper-cli"


class WhisperSTT:
    """Records microphone audio to a 16kHz mono WAV and transcribes via whisper-cli."""

    def __init__(
        self,
        config: ConfigStore | None = None,
        *,
        whisper_bin: Path | str | None = None,
        models_dir: Path | str | None = None,
    ) -> None:
        self._config = config or ConfigStore()
        self.whisper_bin = (
            Path(whisper_bin) if whisper_bin is not None else DEFAULT_WHISPER_CLI_BIN
        )
        self.models_dir = Path(models_dir) if models_dir is not None else WHISPER_MODELS_DIR
        self._record_proc: subprocess.Popen[bytes] | None = None
        self._temp_wav: Path | None = None

    @property
    def is_recording(self) -> bool:
        return self._record_proc is not None and self._record_proc.poll() is None

    def resolve_model_path(self, model_name: str | None = None) -> Path:
        name = (model_name or self._config.get("whisper_model_name", "small.en") or "small.en").strip()
        if not name.startswith("ggml-"):
            filename = f"ggml-{name}"
        else:
            filename = name
        if not filename.endswith(".bin"):
            filename = f"{filename}.bin"
        return (self.models_dir / filename).resolve()

    def _build_record_command(self, output_wav: Path) -> list[str]:
        if shutil.which("pw-record"):
            return [
                "pw-record",
                "--rate=16000",
                "--channels=1",
                "--format=s16",
                str(output_wav),
            ]
        if shutil.which("rec"):
            return [
                "rec",
                "-q",
                "-r",
                "16000",
                "-c",
                "1",
                "-b",
                "16",
                str(output_wav),
            ]
        raise FileNotFoundError("Neither 'pw-record' nor 'rec' (sox) was found on PATH")

    def start_recording(self) -> Path:
        """Start capturing microphone input into a temporary 16kHz mono WAV file."""
        if self.is_recording:
            raise RuntimeError("Recording is already in progress")

        fd, tmp_name = tempfile.mkstemp(prefix="lore_stt_", suffix=".wav")
        Path(tmp_name).unlink(missing_ok=True)
        try:
            # Close the pre-created fd; the recorder writes directly to the path.
            import os

            os.close(fd)
        except OSError:
            pass

        wav_path = Path(tmp_name)
        cmd = self._build_record_command(wav_path)
        logger.info("Starting audio capture: %s", " ".join(cmd))
        self._temp_wav = wav_path
        self._record_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return wav_path

    def transcribe_file(
        self,
        audio_path: Path | str,
        *,
        model_name: str | None = None,
        timeout: float = 120.0,
    ) -> str:
        """Transcribe an existing audio file via whisper-cli."""
        wav_path = Path(audio_path).expanduser().resolve()
        if not wav_path.is_file():
            raise FileNotFoundError(f"Audio file not found: {wav_path}")
        if not self.whisper_bin.is_file():
            raise FileNotFoundError(f"whisper-cli binary not found: {self.whisper_bin}")

        model_path = self.resolve_model_path(model_name)
        if not model_path.is_file():
            raise FileNotFoundError(f"Whisper model not found: {model_path}")

        cmd = [
            str(self.whisper_bin),
            "-m",
            str(model_path),
            "-f",
            str(wav_path),
            "-nt",  # no timestamps
            "-np",  # no extra prints
        ]
        result = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"whisper-cli failed (exit {result.returncode}): {result.stderr.strip()}"
            )
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        return " ".join(lines)

    def stop_and_transcribe(
        self,
        *,
        model_name: str | None = None,
        timeout: float = 120.0,
    ) -> str:
        """Stop recording, transcribe the captured WAV file, and remove temp audio."""
        proc = self._record_proc
        wav_path = self._temp_wav
        self._record_proc = None
        self._temp_wav = None

        if proc is None or wav_path is None:
            raise RuntimeError("No active recording to stop")

        try:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=5)
            return self.transcribe_file(wav_path, model_name=model_name, timeout=timeout)
        finally:
            wav_path.unlink(missing_ok=True)

    def cancel_recording(self) -> None:
        """Abort any active recording and delete its temporary file."""
        proc = self._record_proc
        wav_path = self._temp_wav
        self._record_proc = None
        self._temp_wav = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if wav_path is not None:
            wav_path.unlink(missing_ok=True)
