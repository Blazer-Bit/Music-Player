"""Shared, bounded artwork preparation for Tk views.

The worker only handles bytes and Pillow images. Callbacks run when the Tk
thread calls ``drain``; each view creates and owns its own PhotoImage.
"""

from __future__ import annotations

import base64
import io
import logging
import queue
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Callable

try:
    from mutagen._file import File as MutagenFile  # type: ignore
except ImportError:
    MutagenFile = None  # type: ignore

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore


def extract_artwork_bytes(path: Path) -> bytes | None:
    """Read embedded artwork without creating any Tk objects."""
    if MutagenFile is None:
        return None
    meta = MutagenFile(path)
    if not meta:
        return None
    pictures = getattr(meta, "pictures", None)
    if pictures:
        return pictures[0].data
    tags = getattr(meta, "tags", None)
    if not tags:
        return None
    try:
        for value in tags.values():
            if getattr(value, "FrameID", None) == "APIC" and hasattr(value, "data"):
                return value.data
    except Exception:
        pass
    try:
        apic = tags.get("APIC:")
        if apic and hasattr(apic, "data"):
            return apic.data
    except Exception:
        pass
    for key in ("metadata_block_picture", "METADATA_BLOCK_PICTURE"):
        try:
            raw_values = tags.get(key)
            values = raw_values if isinstance(raw_values, (list, tuple)) else [raw_values]
            for encoded in values:
                if encoded:
                    from mutagen.flac import Picture  # type: ignore
                    picture = Picture(base64.b64decode(str(encoded)))
                    if picture.data:
                        return picture.data
        except Exception:
            pass
    for key in ("coverart", "COVERART"):
        try:
            raw_values = tags.get(key)
            values = raw_values if isinstance(raw_values, (list, tuple)) else [raw_values]
            for encoded in values:
                if encoded:
                    decoded = base64.b64decode(str(encoded))
                    if decoded:
                        return decoded
        except Exception:
            pass
    return None


class ArtworkService:
    def __init__(
        self,
        *,
        extract: Callable[[Path], bytes | None] = extract_artwork_bytes,
        max_entries: int = 32,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self._extract = extract
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._cache: OrderedDict[tuple[object, ...], bytes] = OrderedDict()
        self._cache_bytes = 0
        self._lock = threading.Lock()
        self._jobs: queue.Queue[tuple[int, Path, tuple[object, ...], tuple[object, ...], int] | None] = queue.Queue()
        self._results: queue.Queue[tuple[int, bytes | None]] = queue.Queue()
        self._callbacks: dict[int, Callable[[bytes | None], None]] = {}
        self._next_id = 0
        self._closed = False
        self._worker = threading.Thread(target=self._run, daemon=True, name="music-artwork")
        self._worker.start()

    def _get_cached(self, key: tuple[object, ...]) -> bytes | None:
        with self._lock:
            value = self._cache.get(key)
            if value is not None:
                self._cache.move_to_end(key)
            return value

    def _put_cached(self, key: tuple[object, ...], value: bytes) -> None:
        if len(value) > self._max_bytes or self._max_entries < 1:
            return
        with self._lock:
            old = self._cache.pop(key, None)
            if old is not None:
                self._cache_bytes -= len(old)
            self._cache[key] = value
            self._cache_bytes += len(value)
            while len(self._cache) > self._max_entries or self._cache_bytes > self._max_bytes:
                _, evicted = self._cache.popitem(last=False)
                self._cache_bytes -= len(evicted)

    def request(
        self,
        path: Path,
        file_size: int,
        mtime_ns: int,
        size: int,
        callback: Callable[[bytes | None], None],
    ) -> int:
        if self._closed:
            return -1
        self._next_id += 1
        request_id = self._next_id
        self._callbacks[request_id] = callback
        identity = (str(path.resolve()).casefold(), file_size, mtime_ns)
        raw_key = (*identity, "raw")
        rendered_key = (*identity, "rendered", size)
        cached = self._get_cached(rendered_key)
        if cached is not None:
            self._results.put((request_id, cached or None))
        else:
            self._jobs.put((request_id, path, raw_key, rendered_key, size))
        return request_id

    def cancel(self, request_id: int | None) -> None:
        if request_id is not None:
            self._callbacks.pop(request_id, None)

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            request_id, path, raw_key, rendered_key, size = job
            if self._closed or request_id not in self._callbacks:
                continue
            rendered: bytes | None = None
            try:
                raw = self._get_cached(raw_key)
                if raw is None:
                    raw = self._extract(path)
                    self._put_cached(raw_key, raw or b"")
                if raw and Image is not None:
                    with Image.open(io.BytesIO(raw)) as image:
                        image.load()
                        resampling = getattr(Image, "Resampling", None)
                        image.thumbnail((size, size), resampling.LANCZOS if resampling else Image.LANCZOS)
                        output = io.BytesIO()
                        image.convert("RGBA").save(output, "PNG")
                        rendered = output.getvalue()
            except Exception as err:
                logging.debug("Could not prepare album art for %s: %s", path, err)
            self._put_cached(rendered_key, rendered or b"")
            self._results.put((request_id, rendered))

    def drain(self) -> None:
        while True:
            try:
                request_id, rendered = self._results.get_nowait()
            except queue.Empty:
                return
            callback = self._callbacks.pop(request_id, None)
            if callback is not None and not self._closed:
                callback(rendered)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._callbacks.clear()
        self._jobs.put(None)
        self._worker.join(timeout=2)
        with self._lock:
            self._cache.clear()
            self._cache_bytes = 0
