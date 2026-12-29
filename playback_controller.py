"""Single playback state and pygame transport for the main player and future views."""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Final, Iterable, Optional

import pygame


@dataclass(slots=True)
class TrackInfo:
    path: Path
    duration: int = 0
    title: str = ""
    artist: str = ""
    album: str = ""
    normalized_path: str = ""
    search_blob: str = ""
    file_size: int = 0
    mtime_ns: int = 0

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def display_title(self) -> str:
        return self.title or self.path.stem


class RepeatMode:
    OFF: Final[int] = 0
    ALL: Final[int] = 1
    ONE: Final[int] = 2
    _LABELS: Final[dict[int, str]] = {OFF: "Repeat: Off", ALL: "Repeat: All", ONE: "Repeat: One"}

    @classmethod
    def next_mode(cls, current: int) -> int:
        return (current + 1) % len(cls._LABELS)

    @classmethod
    def label(cls, mode: int) -> str:
        return cls._LABELS.get(mode, cls._LABELS[cls.OFF])


@dataclass(frozen=True, slots=True)
class TrackSnapshot:
    path: Path
    normalized_path: str
    duration: int
    title: str
    artist: str
    album: str
    file_size: int
    mtime_ns: int

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def display_title(self) -> str:
        return self.title or self.path.stem


@dataclass(frozen=True, slots=True)
class PlaybackSnapshot:
    queue: tuple[TrackSnapshot, ...]
    queue_revision: int
    current_index: int
    track: TrackSnapshot | None
    track_generation: int
    status: str
    position_s: float
    duration_s: float
    volume: float
    muted_volume_backup: float
    is_muted: bool
    shuffle_enabled: bool
    repeat_mode: int


@dataclass(frozen=True, slots=True)
class PositionUpdate:
    track_generation: int
    position_s: float
    duration_s: float


@dataclass(frozen=True, slots=True)
class CommandFailure:
    command: str
    code: str
    message: str
    track_path: Path | None


class PygameMusicBackend:
    END_EVENT: Final[int] = pygame.USEREVENT + 1

    def start(self, volume: float) -> None:
        pygame.mixer.pre_init(44100, -16, 2, buffer=1024 * 4)
        pygame.init()
        pygame.mixer.music.set_endevent(self.END_EVENT)
        pygame.mixer.music.set_volume(volume)

    def close(self) -> None:
        pygame.mixer.quit()

    def load(self, path: Path) -> None:
        pygame.mixer.music.load(path.as_posix())

    def play(self, *, fade_ms: int = 0, start: float = 0.0) -> None:
        pygame.mixer.music.play(fade_ms=fade_ms, start=start)

    def pause(self) -> None:
        pygame.mixer.music.pause()

    def unpause(self) -> None:
        pygame.mixer.music.unpause()

    def stop_safely(self) -> None:
        pygame.mixer.music.set_endevent(0)
        try:
            pygame.mixer.music.stop()
            pygame.event.clear(self.END_EVENT)
        finally:
            pygame.mixer.music.set_endevent(self.END_EVENT)

    def get_busy(self) -> bool:
        return bool(pygame.mixer.music.get_busy())

    def get_pos(self) -> int:
        return int(pygame.mixer.music.get_pos())

    def seek(self, seconds: float, paused: bool) -> None:
        # The existing player restarts at an absolute position first, then
        # falls back to set_pos for formats that reject a play start position.
        self.stop_safely()
        try:
            self.play(start=seconds)
        except Exception:
            self.play()
            pygame.mixer.music.set_pos(seconds)
        if paused:
            self.pause()

    def set_volume(self, value: float) -> None:
        pygame.mixer.music.set_volume(value)

    def poll_end_events(self) -> int:
        return len(pygame.event.get([self.END_EVENT]))


class PlaybackController:
    def __init__(
        self,
        backend: PygameMusicBackend,
        *,
        volume: float = 0.7,
        muted_volume_backup: float = 0.7,
        is_muted: bool = False,
        shuffle_enabled: bool = False,
        repeat_mode: int = RepeatMode.OFF,
    ) -> None:
        self.backend = backend
        self._tracks: list[TrackInfo] = []
        self._queue_snapshot: tuple[TrackSnapshot, ...] = ()
        self.queue_revision = 0
        self.current_index = -1
        self.track_generation = 0
        self.status = "stopped"
        self.position_s = 0.0
        self.seek_offset_secs = 0.0
        self.volume = max(0.0, min(1.0, float(volume)))
        self.muted_volume_backup = max(0.01, min(1.0, float(muted_volume_backup)))
        self.is_muted = bool(is_muted and self.volume == 0)
        self.shuffle_enabled = bool(shuffle_enabled)
        self.repeat_mode = repeat_mode if repeat_mode in (0, 1, 2) else RepeatMode.OFF
        self.shuffle_order: list[int] | None = None
        self._state_subscribers: list[Callable[[PlaybackSnapshot], None]] = []
        self._position_subscribers: list[Callable[[PositionUpdate], None]] = []
        self._failure_subscribers: list[Callable[[CommandFailure], None]] = []
        self._started = False
        self._closed = False

    @property
    def tracks(self) -> tuple[TrackInfo, ...]:
        return tuple(self._tracks)

    def start(self) -> None:
        if self._closed or self._started:
            return
        self.backend.start(self.volume)
        self._started = True

    def snapshot(self) -> PlaybackSnapshot:
        track = self._queue_snapshot[self.current_index] if self.status != "stopped" and 0 <= self.current_index < len(self._queue_snapshot) else None
        return PlaybackSnapshot(
            self._queue_snapshot, self.queue_revision, self.current_index, track,
            self.track_generation, self.status, self.position_s,
            float(track.duration) if track else 0.0, self.volume,
            self.muted_volume_backup, self.is_muted, self.shuffle_enabled, self.repeat_mode,
        )

    def _subscribe(self, listeners: list, callback: Callable, replay: bool = False) -> Callable[[], None]:
        if self._closed:
            return lambda: None
        listeners.append(callback)
        if replay:
            callback(self.snapshot())

        def unsubscribe() -> None:
            if callback in listeners:
                listeners.remove(callback)

        return unsubscribe

    def subscribe_state(self, callback: Callable[[PlaybackSnapshot], None]) -> Callable[[], None]:
        return self._subscribe(self._state_subscribers, callback, True)

    def subscribe_position(self, callback: Callable[[PositionUpdate], None]) -> Callable[[], None]:
        return self._subscribe(self._position_subscribers, callback)

    def subscribe_failures(self, callback: Callable[[CommandFailure], None]) -> Callable[[], None]:
        return self._subscribe(self._failure_subscribers, callback)

    def _notify_state(self) -> None:
        if not self._closed:
            state = self.snapshot()
            for callback in tuple(self._state_subscribers):
                callback(state)

    def _notify_position(self) -> None:
        if not self._closed:
            update = PositionUpdate(self.track_generation, self.position_s, self.snapshot().duration_s)
            for callback in tuple(self._position_subscribers):
                callback(update)

    def _fail(self, command: str, code: str, error: Exception | str, path: Path | None = None) -> None:
        if not self._closed:
            event = CommandFailure(command, code, str(error), path)
            for callback in tuple(self._failure_subscribers):
                callback(event)

    @staticmethod
    def _key(track: TrackInfo) -> str:
        return track.normalized_path or str(track.path.resolve()).casefold()

    def _set_queue_snapshot(self) -> None:
        new_queue = tuple(
            TrackSnapshot(
                track.path, self._key(track), track.duration, track.title, track.artist,
                track.album, track.file_size, track.mtime_ns,
            )
            for track in self._tracks
        )
        if new_queue != self._queue_snapshot:
            self._queue_snapshot = new_queue
            self.queue_revision += 1
            self.shuffle_order = None
        self._notify_state()

    def replace_queue(self, tracks: Iterable[TrackInfo]) -> None:
        if self._closed:
            return
        self._stop_backend()
        self._tracks = list(tracks)
        self.current_index = 0 if self._tracks else -1
        self.status = "stopped"
        self.position_s = self.seek_offset_secs = 0.0
        self.track_generation += 1
        self._set_queue_snapshot()
        self._notify_position()

    def sync_queue(self, tracks: Iterable[TrackInfo]) -> None:
        if self._closed:
            return
        old_index = self.current_index
        old_key = self._key(self._tracks[old_index]) if 0 <= old_index < len(self._tracks) else None
        self._tracks = list(tracks)
        self.current_index = next((i for i, track in enumerate(self._tracks) if self._key(track) == old_key), -1)
        if self.current_index < 0:
            if self.status != "stopped":
                self._stop_backend()
                self.track_generation += 1
            self.status = "stopped"
            self.position_s = self.seek_offset_secs = 0.0
            self.current_index = min(max(old_index, 0), len(self._tracks) - 1) if self._tracks else -1
            self._notify_position()
        self._set_queue_snapshot()

    def _stop_backend(self) -> None:
        if self._started:
            self.backend.stop_safely()

    def _start_index(self, index: int, *, fade_ms: int = 250, command: str = "play") -> bool:
        if self._closed or not 0 <= index < len(self._tracks):
            return False
        track = self._tracks[index]
        self._stop_backend()
        self.current_index = index
        self.track_generation += 1
        self.status = "stopped"
        self.position_s = self.seek_offset_secs = 0.0
        try:
            self.backend.load(track.path)
            self.backend.play(fade_ms=fade_ms)
        except Exception as err:
            self._stop_backend()
            self._notify_state()
            self._notify_position()
            self._fail(command, "play_failed", err, track.path)
            return False
        self.status = "playing"
        self._notify_state()
        self._notify_position()
        return True

    def play(self, index: int | None = None) -> bool:
        if self._closed:
            return False
        if index is None and self.status == "paused":
            return self.toggle_pause()
        if index is None and self.status == "playing":
            return True
        target = index if index is not None else (self.current_index if self.current_index >= 0 else 0)
        return self._start_index(target)

    def toggle_pause(self) -> bool:
        if self._closed:
            return False
        if self.status == "stopped":
            return self.play()
        try:
            if self.status == "paused":
                self.backend.unpause()
                self.status = "playing"
            else:
                self.backend.pause()
                self.status = "paused"
        except Exception as err:
            self._fail("toggle_pause", "transport_failed", err, self._active_path())
            return False
        self._notify_state()
        return True

    def _active_path(self) -> Path | None:
        return self._tracks[self.current_index].path if 0 <= self.current_index < len(self._tracks) else None

    def stop(self) -> None:
        if self._closed:
            return
        self._stop_backend()
        self.status = "stopped"
        self.position_s = self.seek_offset_secs = 0.0
        self.track_generation += 1
        self._notify_state()
        self._notify_position()

    def _reset_shuffle_order(self, keep_current_first: bool = True) -> None:
        if not self.shuffle_enabled or not self._tracks:
            self.shuffle_order = None
            return
        order = list(range(len(self._tracks)))
        random.shuffle(order)
        if keep_current_first and self.current_index in order:
            order.remove(self.current_index)
            order.insert(0, self.current_index)
        elif len(order) > 1 and order[0] == self.current_index:
            order.append(order.pop(0))
        self.shuffle_order = order

    def _next_index(self, allow_wrap: bool) -> int | None:
        if not self._tracks:
            return None
        if self.current_index == -1:
            return 0
        if self.shuffle_enabled and len(self._tracks) > 1:
            if self.shuffle_order is None or len(self.shuffle_order) != len(self._tracks) or self.current_index not in self.shuffle_order:
                self._reset_shuffle_order()
            assert self.shuffle_order is not None
            position = self.shuffle_order.index(self.current_index)
            if position + 1 < len(self.shuffle_order):
                return self.shuffle_order[position + 1]
            if allow_wrap:
                self._reset_shuffle_order(False)
                return self.shuffle_order[0] if self.shuffle_order else None
            return None
        candidate = self.current_index + 1
        return candidate if candidate < len(self._tracks) else (0 if allow_wrap else None)

    def _previous_index(self, allow_wrap: bool) -> int | None:
        if not self._tracks:
            return None
        if self.current_index == -1:
            return 0
        if self.shuffle_enabled and len(self._tracks) > 1:
            if self.shuffle_order is None or len(self.shuffle_order) != len(self._tracks) or self.current_index not in self.shuffle_order:
                self._reset_shuffle_order()
            assert self.shuffle_order is not None
            position = self.shuffle_order.index(self.current_index)
            return self.shuffle_order[position - 1] if position > 0 else (self.shuffle_order[-1] if allow_wrap else None)
        candidate = self.current_index - 1
        return candidate if candidate >= 0 else (len(self._tracks) - 1 if allow_wrap else None)

    def next(self) -> bool:
        index = self._next_index(True)
        return self._start_index(index, command="next") if index is not None else False

    def previous(self) -> bool:
        index = self._previous_index(True)
        return self._start_index(index, command="previous") if index is not None else False

    def set_shuffle(self, enabled: bool) -> None:
        if self._closed:
            return
        self.shuffle_enabled = bool(enabled)
        self._reset_shuffle_order()
        self._notify_state()

    def set_repeat(self, mode: int) -> None:
        if self._closed:
            return
        self.repeat_mode = mode if mode in (0, 1, 2) else RepeatMode.OFF
        self._notify_state()

    def seek(self, seconds: float) -> bool:
        if self._closed or self.status == "stopped":
            return False
        duration = self._tracks[self.current_index].duration
        target = max(0.0, min(float(seconds), float(duration))) if duration else max(0.0, float(seconds))
        try:
            self.backend.seek(target, self.status == "paused")
        except Exception as err:
            self._fail("seek", "seek_failed", err, self._active_path())
            return False
        self.seek_offset_secs = self.position_s = target
        self._notify_state()
        self._notify_position()
        return True

    def set_volume(self, value: float) -> None:
        if self._closed:
            return
        target = max(0.0, min(1.0, float(value)))
        try:
            self.backend.set_volume(target)
        except Exception as err:
            self._fail("set_volume", "volume_failed", err, self._active_path())
            return
        self.volume = target
        self.is_muted = False
        if target > 0:
            self.muted_volume_backup = target
        self._notify_state()

    def adjust_volume(self, delta: float) -> None:
        self.set_volume(self.volume + delta)

    def toggle_mute(self) -> None:
        if self.is_muted or self.volume == 0:
            self.set_volume(self.muted_volume_backup)
        else:
            try:
                self.backend.set_volume(0.0)
            except Exception as err:
                self._fail("set_volume", "volume_failed", err, self._active_path())
                return
            self.volume = 0.0
            self.is_muted = True
            self._notify_state()

    def poll(self) -> None:
        if self._closed or not self._started:
            return
        ends = self.backend.poll_end_events()
        if ends and self.status == "playing":
            if self.repeat_mode == RepeatMode.ONE:
                self._start_index(self.current_index, fade_ms=0, command="automatic_next")
            else:
                index = self._next_index(self.repeat_mode == RepeatMode.ALL)
                if index is None:
                    self.stop()
                else:
                    self._start_index(index, fade_ms=0, command="automatic_next")
        if self.status != "playing":
            return
        position_ms = self.backend.get_pos()
        if position_ms < 0:
            return
        duration = self._tracks[self.current_index].duration
        position = self.seek_offset_secs + position_ms / 1000.0
        if duration:
            position = min(position, float(duration))
        if position != self.position_s:
            self.position_s = position
            self._notify_position()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._state_subscribers.clear()
        self._position_subscribers.clear()
        self._failure_subscribers.clear()
        if self._started:
            self.backend.stop_safely()
            self.backend.close()
