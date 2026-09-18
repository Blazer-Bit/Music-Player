"""Asynchronous local and LRCLIB lyrics lookup; callbacks run when drain is called."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import queue
import re
import threading
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from playback_controller import TrackSnapshot


CACHE_VERSION = 1
CACHE_MISS_TTL_SECONDS = 6 * 60 * 60
DEFAULT_CACHE_DIR = Path.home() / ".offline_music_player_cache" / "lyrics"
_STAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_OFFSET = re.compile(r"^\[offset:([+-]?\d+)\]$", re.IGNORECASE)
_META = re.compile(r"^\[[a-z]+:.*\]$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class LyricLine:
    time_s: float
    text: str


@dataclass(frozen=True, slots=True)
class LyricsResult:
    status: str  # found, unavailable, rate_limited, error, instrumental
    source: str  # embedded, sidecar, cache, lrclib, none
    lines: tuple[LyricLine, ...] = ()
    plain_text: str = ""
    provider_id: int | None = None
    message: str = ""

    @property
    def synchronized(self) -> bool:
        return bool(self.lines)


class ProviderRateLimited(Exception):
    def __init__(self, retry_after: str | None):
        super().__init__("Lyrics provider is temporarily unavailable")
        self.retry_after = retry_after


def active_line_index(lines: tuple[LyricLine, ...], position_s: float) -> int:
    """Return the most recent timed line, or -1 before the first line."""
    return bisect_right(lines, position_s, key=lambda line: line.time_s) - 1


def retry_after_seconds(value: str | None, now: datetime | None = None) -> float:
    """Parse both RFC HTTP-date and delay-seconds; cap an untrusted cooldown."""
    if not value:
        return 60.0
    value = value.strip()
    if value.isdecimal():
        return min(float(value), 3600.0)
    try:
        target = parsedate_to_datetime(value)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        return min(3600.0, max(0.0, (target - current).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 60.0


def parse_lrc(text: str) -> LyricsResult:
    offset_ms = 0
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for raw in raw_lines:
        offset = _OFFSET.match(raw.strip())
        if offset:
            offset_ms = int(offset.group(1))
    lines: list[LyricLine] = []
    plain: list[str] = []
    for raw in raw_lines:
        content = raw.strip()
        stamps = list(_STAMP.finditer(content))
        if stamps:
            words = _STAMP.sub("", content).strip()
            if words:
                plain.append(words)
            for stamp in stamps:
                fraction = stamp.group(3) or "0"
                seconds = int(stamp.group(1)) * 60 + int(stamp.group(2)) + int(fraction) / 10 ** len(fraction)
                lines.append(LyricLine(max(0.0, round(seconds + offset_ms / 1000, 3)), words))
        elif content and not _META.match(content):
            plain.append(content)
    lines.sort(key=lambda line: line.time_s)
    return LyricsResult("found" if lines or plain else "unavailable", "none", tuple(lines), "\n".join(plain))


def read_embedded_lyrics(track: TrackSnapshot) -> str | None:
    try:
        from mutagen import File
        media = File(track.path, easy=False)
        tags = getattr(media, "tags", None)
        if not tags:
            return None
        # ID3 frames are addressed by frame id; Vorbis and MP4 use tag keys.
        if hasattr(tags, "getall"):
            for frame in tags.getall("SYLT"):
                parts = getattr(frame, "text", ())
                if parts and getattr(frame, "format", None) == 2:  # milliseconds, not MPEG frames
                    return "\n".join(f"[{int(ms)//60000:02d}:{int(ms)%60000/1000:06.3f}] {words}" for words, ms in parts)
            for frame in tags.getall("USLT"):
                if getattr(frame, "text", ""):
                    return str(frame.text)
        for key in ("SYNCEDLYRICS", "LYRICS", "UNSYNCEDLYRICS", "lyrics", "\xa9lyr"):
            value = tags.get(key) if hasattr(tags, "get") else None
            if value:
                if isinstance(value, (list, tuple)):
                    value = value[0]
                if isinstance(value, bytes):
                    return value.decode("utf-8-sig", errors="replace")
                return str(value)
    except Exception as err:
        logging.debug("Could not read embedded lyrics for %s: %s", track.path, err)
    return None


def _normalized(value: str) -> str:
    value = re.sub(r"\([^)]*(?:remaster|live|version)[^)]*\)", "", value, flags=re.IGNORECASE)
    return re.sub(r"[^\w]+", "", value.casefold())


def _candidate_matches(candidate: dict, track: TrackSnapshot) -> bool:
    if _normalized(str(candidate.get("trackName", ""))) != _normalized(track.title or track.path.stem):
        return False
    if track.artist and _normalized(str(candidate.get("artistName", ""))) != _normalized(track.artist):
        return False
    try:
        duration = float(candidate.get("duration") or 0)
    except (TypeError, ValueError):
        return False
    return not (track.duration and duration and abs(track.duration - duration) > 8)


def _get_json(url: str) -> object | None:
    request = Request(url, headers={"User-Agent": "OfflineMusicPlayer/2.3.1 (local lyrics client)",
                                    "Accept": "application/json"})
    try:
        with urlopen(request, timeout=6) as response:
            return json.load(response)
    except HTTPError as err:
        if err.code == 404:
            return None
        if err.code in (429, 503):
            raise ProviderRateLimited(err.headers.get("Retry-After")) from err
        raise


def fetch_lrclib(track: TrackSnapshot) -> dict | None:
    """Use exact metadata first, then a conservative search for title variants."""
    title = track.title or track.path.stem
    if not title or not track.artist:
        return None
    params = {"track_name": title, "artist_name": track.artist}
    if track.album:
        params["album_name"] = track.album
    if track.duration:
        params["duration"] = str(track.duration)
    exact = _get_json("https://lrclib.net/api/get?" + urlencode(params))
    if isinstance(exact, dict) and _candidate_matches(exact, track):
        return exact
    results = _get_json("https://lrclib.net/api/search?" + urlencode({"track_name": title, "artist_name": track.artist}))
    if not isinstance(results, list):
        return None
    matches = [item for item in results if isinstance(item, dict) and _candidate_matches(item, track)]
    if track.album:
        album = _normalized(track.album)
        matches.sort(key=lambda item: _normalized(str(item.get("albumName", ""))) != album)
    matches.sort(key=lambda item: not bool(item.get("syncedLyrics")))
    return matches[0] if matches else None


class LyricsService:
    def __init__(self, *, cache_dir: Path = DEFAULT_CACHE_DIR,
                 embedded_reader: Callable[[TrackSnapshot], str | None] = read_embedded_lyrics,
                 provider: Callable[[TrackSnapshot], dict | None] = fetch_lrclib) -> None:
        self.cache_dir = cache_dir
        self.embedded_reader = embedded_reader
        self.provider = provider
        self._jobs: queue.Queue[tuple[int, TrackSnapshot, bool] | None] = queue.Queue()
        self._results: queue.Queue[tuple[int, LyricsResult]] = queue.Queue()
        self._callbacks: dict[int, Callable[[LyricsResult], None]] = {}
        self._next_id = 0
        self._closed = False
        self._provider_available_at = 0.0
        self._worker = threading.Thread(target=self._run, name="music-lyrics", daemon=True)
        self._worker.start()

    def request(self, track: TrackSnapshot, callback: Callable[[LyricsResult], None]) -> int:
        return self._submit(track, callback, False)

    def search_again(self, track: TrackSnapshot, callback: Callable[[LyricsResult], None]) -> int:
        """Force an online lookup; Phase 6 exposes this action in the lyrics view."""
        return self._submit(track, callback, True)

    def _submit(self, track: TrackSnapshot, callback: Callable[[LyricsResult], None], force_online: bool) -> int:
        if self._closed:
            return -1
        self._next_id += 1
        self._callbacks[self._next_id] = callback
        self._jobs.put((self._next_id, track, force_online))
        return self._next_id

    def cancel(self, request_id: int | None) -> None:
        if request_id is not None:
            self._callbacks.pop(request_id, None)

    def _cache_path(self, track: TrackSnapshot) -> Path:
        identity = "\0".join((track.path.resolve().as_posix().casefold(), str(track.file_size),
                               str(track.mtime_ns), track.title, track.artist, track.album,
                               str(track.duration), str(CACHE_VERSION)))
        return self.cache_dir / (hashlib.sha256(identity.encode()).hexdigest() + ".json")

    def _read_cache(self, path: Path) -> LyricsResult | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != CACHE_VERSION or data.get("status") not in ("found", "instrumental", "unavailable"):
                return None
            if data["status"] == "unavailable":
                cached_at = float(data["cached_at"])
                if not math.isfinite(cached_at) or time.time() - cached_at >= CACHE_MISS_TTL_SECONDS:
                    return None
            lines = tuple(LyricLine(float(row[0]), str(row[1])) for row in data["lines"])
            if any(not math.isfinite(line.time_s) or line.time_s < 0 or line.time_s > 86400 for line in lines):
                return None
            return LyricsResult(data["status"], "cache", lines, str(data["plain_text"]),
                                data.get("provider_id"))
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            return None

    def _write_cache(self, path: Path, track: TrackSnapshot, result: LyricsResult) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps({
                "version": CACHE_VERSION,
                "source": {"path": str(track.path.resolve()), "size": track.file_size,
                           "mtime_ns": track.mtime_ns},
                "status": result.status, "provider_id": result.provider_id,
                "cached_at": time.time(),
                "lines": [[line.time_s, line.text] for line in result.lines],
                "plain_text": result.plain_text,
            }, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        except OSError as err:
            logging.debug("Could not cache lyrics for %s: %s", track.path, err)

    def _cache_unavailable(self, track: TrackSnapshot) -> LyricsResult:
        result = LyricsResult("unavailable", "none")
        cache_path = self._cache_path(track)
        existing = self._read_cache(cache_path)
        if existing is None or existing.status == "unavailable":
            self._write_cache(cache_path, track, result)
        return result

    def _resolve(self, track: TrackSnapshot, force_online: bool) -> LyricsResult:
        if not force_online:
            for source, content in (("embedded", self.embedded_reader(track)),):
                if content:
                    parsed = parse_lrc(content)
                    if parsed.status == "found":
                        return LyricsResult("found", source, parsed.lines, parsed.plain_text)
            for suffix in (".lrc", ".txt"):
                path = track.path.with_suffix(suffix)
                try:
                    content = path.read_text(encoding="utf-8-sig")
                except UnicodeError:
                    try:
                        content = path.read_text(encoding="utf-16")
                    except (UnicodeError, OSError):
                        continue
                except OSError:
                    continue
                parsed = parse_lrc(content)
                if parsed.status == "found":
                    return LyricsResult("found", "sidecar", parsed.lines, parsed.plain_text)
            cached = self._read_cache(self._cache_path(track))
            if cached is not None:
                return cached
        if time.monotonic() < self._provider_available_at:
            return LyricsResult("rate_limited", "none", message="Lyrics provider is cooling down")
        try:
            candidate = self.provider(track)
        except ProviderRateLimited as err:
            self._provider_available_at = time.monotonic() + retry_after_seconds(err.retry_after)
            return LyricsResult("rate_limited", "none", message=str(err))
        except (HTTPError, URLError, OSError, ValueError, TimeoutError) as err:
            logging.debug("Lyrics lookup failed for %s: %s", track.path, err)
            return LyricsResult("error", "none", message=str(err))
        if not isinstance(candidate, dict):
            return self._cache_unavailable(track)
        try:
            provider_id = int(candidate["id"]) if candidate.get("id") is not None else None
        except (TypeError, ValueError):
            provider_id = None
        if candidate.get("instrumental"):
            result = LyricsResult("instrumental", "lrclib", provider_id=provider_id)
        else:
            synced = candidate.get("syncedLyrics")
            plain = candidate.get("plainLyrics")
            parsed = parse_lrc(synced) if isinstance(synced, str) and synced.strip() else LyricsResult("unavailable", "none")
            if parsed.status == "found" and parsed.lines:
                result = LyricsResult("found", "lrclib", parsed.lines,
                                      plain if isinstance(plain, str) and plain.strip() else parsed.plain_text, provider_id)
            elif isinstance(plain, str) and plain.strip():
                result = LyricsResult("found", "lrclib", plain_text=plain.strip(), provider_id=provider_id)
            elif parsed.plain_text:
                result = LyricsResult("found", "lrclib", plain_text=parsed.plain_text, provider_id=provider_id)
            else:
                return self._cache_unavailable(track)
        self._write_cache(self._cache_path(track), track, result)
        return result

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            request_id, track, force_online = job
            if self._closed or request_id not in self._callbacks:
                continue
            try:
                result = self._resolve(track, force_online)
            except Exception as err:
                logging.exception("Unexpected lyrics lookup failure for %s", track.path)
                result = LyricsResult("error", "none", message=str(err))
            self._results.put((request_id, result))

    def drain(self) -> None:
        while True:
            try:
                request_id, result = self._results.get_nowait()
            except queue.Empty:
                return
            callback = self._callbacks.pop(request_id, None)
            if callback is not None and not self._closed:
                callback(result)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._callbacks.clear()
        self._jobs.put(None)
        self._worker.join(timeout=2)
