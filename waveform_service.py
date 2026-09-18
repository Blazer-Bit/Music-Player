"""Background, cached waveform peaks for supported local audio files."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import queue
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from typing import Callable


CACHE_VERSION = 1
DEFAULT_BINS = 96
DEFAULT_CACHE_DIR = Path.home() / ".offline_music_player_cache" / "waveforms"
SAMPLE_RATE = 8000
SAMPLES_PER_PEAK = 800


class WaveformCancelled(Exception):
    """The track changed while a decode was in progress."""


def _peak(chunk: bytes) -> float:
    if not chunk:
        return 0.0
    samples = memoryview(chunk[: len(chunk) & ~1]).cast("h")
    return min(1.0, max(abs(sample) for sample in samples) / 32768.0) if samples else 0.0


def _compress(peaks: list[float], bins: int) -> tuple[float, ...]:
    if not peaks:
        return tuple(0.0 for _ in range(bins))
    count = len(peaks)
    result = []
    for index in range(bins):
        start = index * count // bins
        end = max(start + 1, math.ceil((index + 1) * count / bins))
        result.append(round(max(peaks[start:end]), 5))
    return tuple(result)


def _find_ffmpeg() -> Path | None:
    executable = shutil.which("ffmpeg")
    if executable:
        return Path(executable)
    bundled = Path.home() / ".spotdl" / "ffmpeg.exe"
    return bundled if bundled.is_file() else None


def decode_wav_peaks(path: Path, bins: int = DEFAULT_BINS,
                     cancelled: Callable[[], bool] | None = None) -> tuple[float, ...]:
    """Standard-library fallback for 16-bit PCM WAV files."""
    with wave.open(str(path), "rb") as audio:
        if audio.getsampwidth() != 2 or audio.getcomptype() != "NONE":
            raise ValueError("WAV fallback requires uncompressed 16-bit PCM")
        channels = audio.getnchannels()
        frames_per_peak = max(1, audio.getframerate() // 10)
        peaks = []
        while chunk := audio.readframes(frames_per_peak):
            if cancelled is not None and cancelled():
                raise WaveformCancelled()
            if len(chunk) % (2 * channels):
                chunk = chunk[: len(chunk) - len(chunk) % (2 * channels)]
            peaks.append(_peak(chunk))
    return _compress(peaks, bins)


def decode_audio_peaks(path: Path, bins: int = DEFAULT_BINS,
                       cancelled: Callable[[], bool] | None = None) -> tuple[float, ...]:
    """Stream FFmpeg's mono PCM output without retaining decoded audio."""
    if cancelled is not None and cancelled():
        raise WaveformCancelled()
    ffmpeg = _find_ffmpeg()
    if ffmpeg is None:
        if path.suffix.casefold() == ".wav":
            return decode_wav_peaks(path, bins, cancelled)
        raise RuntimeError("FFmpeg is unavailable for this audio format")
    command = [str(ffmpeg), "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    peaks = []
    try:
        assert process.stdout is not None
        while chunk := process.stdout.read(SAMPLES_PER_PEAK * 2):
            if cancelled is not None and cancelled():
                raise WaveformCancelled()
            peaks.append(_peak(chunk))
        if process.wait(timeout=5) != 0:
            raise RuntimeError("FFmpeg could not decode this file")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
    return _compress(peaks, bins)


class WaveformService:
    def __init__(
        self,
        *,
        cache_dir: Path = DEFAULT_CACHE_DIR,
        decoder: Callable[[Path, int], tuple[float, ...]] = decode_audio_peaks,
        bins: int = DEFAULT_BINS,
    ) -> None:
        self.cache_dir = cache_dir
        self.decoder = decoder
        self.bins = bins
        self._jobs: queue.Queue[tuple[int, Path, int, int] | None] = queue.Queue()
        self._results: queue.Queue[tuple[int, tuple[float, ...] | None]] = queue.Queue()
        self._callbacks: dict[int, Callable[[tuple[float, ...] | None], None]] = {}
        self._next_id = 0
        self._closed = False
        self._worker = threading.Thread(target=self._run, daemon=True, name="music-waveform")
        self._worker.start()

    def _cache_path(self, path: Path, file_size: int, mtime_ns: int) -> Path:
        identity = f"{path.resolve().as_posix().casefold()}\0{file_size}\0{mtime_ns}\0{self.bins}\0{CACHE_VERSION}"
        return self.cache_dir / (hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json")

    def request(self, path: Path, file_size: int, mtime_ns: int,
                callback: Callable[[tuple[float, ...] | None], None]) -> int:
        if self._closed:
            return -1
        self._next_id += 1
        request_id = self._next_id
        self._callbacks[request_id] = callback
        self._jobs.put((request_id, path, file_size, mtime_ns))
        return request_id

    def cancel(self, request_id: int | None) -> None:
        if request_id is not None:
            self._callbacks.pop(request_id, None)

    def _read_cache(self, cache_path: Path) -> tuple[float, ...] | None:
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            peaks = raw["peaks"]
            if raw.get("version") != CACHE_VERSION or not isinstance(peaks, list) or len(peaks) != self.bins:
                return None
            if not all(isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 1 for value in peaks):
                return None
            return tuple(float(value) for value in peaks)
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _write_cache(self, cache_path: Path, path: Path, file_size: int, mtime_ns: int,
                     peaks: tuple[float, ...]) -> None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({
                "version": CACHE_VERSION,
                "source": {"path": str(path.resolve()), "size": file_size, "mtime_ns": mtime_ns},
                "bins": self.bins,
                "peaks": peaks,
            }), encoding="utf-8")
            temporary.replace(cache_path)
        except OSError as err:
            logging.debug("Could not cache waveform for %s: %s", path, err)

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            request_id, path, file_size, mtime_ns = job
            if self._closed or request_id not in self._callbacks:
                continue
            cache_path = self._cache_path(path, file_size, mtime_ns)
            peaks = self._read_cache(cache_path)
            if peaks is None:
                try:
                    if self.decoder is decode_audio_peaks:
                        peaks = decode_audio_peaks(path, self.bins,
                                                   lambda: self._closed or request_id not in self._callbacks)
                    else:
                        peaks = self.decoder(path, self.bins)
                    if len(peaks) != self.bins:
                        raise ValueError("Decoder returned an unexpected number of peaks")
                    self._write_cache(cache_path, path, file_size, mtime_ns, peaks)
                except WaveformCancelled:
                    continue
                except Exception as err:
                    logging.debug("Could not create waveform for %s: %s", path, err)
                    peaks = None
            self._results.put((request_id, peaks))

    def drain(self) -> None:
        while True:
            try:
                request_id, peaks = self._results.get_nowait()
            except queue.Empty:
                return
            callback = self._callbacks.pop(request_id, None)
            if callback is not None and not self._closed:
                callback(peaks)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._callbacks.clear()
        self._jobs.put(None)
        self._worker.join(timeout=2)
