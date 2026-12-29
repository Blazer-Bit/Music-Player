from __future__ import annotations

import base64
import codecs
import difflib
import json
import logging
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Iterable, Optional
from urllib.parse import parse_qs, urlparse

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from desktop_overlay import DesktopOverlay
from desktop_lyrics import DesktopLyrics
from desktop_artwork import DesktopArtwork
from desktop_controls import DesktopControls
from desktop_metadata import DesktopMetadata
from overlay_placement import enable_per_monitor_dpi_awareness
from overlay_resources import ArtworkService
from waveform_service import WaveformService
from lyrics_service import LyricsService
from widget_manager import WidgetManager, OVERLAY_ID

LYRICS_WIDGET_ID = "desktop_lyrics"
ARTWORK_WIDGET_ID = "desktop_artwork"
CONTROLS_WIDGET_ID = "desktop_controls"
METADATA_WIDGET_ID = "desktop_metadata"
from playback_controller import (
    CommandFailure,
    PlaybackController,
    PlaybackSnapshot,
    PositionUpdate,
    PygameMusicBackend,
    RepeatMode,
    TrackInfo,
)

try:
    from mutagen._file import File as MutagenFile  # type: ignore
except ImportError:
    MutagenFile = None  # type: ignore

CONFIG_PATH = Path.home() / ".offline_music_player_v2_3.json"
LEGACY_CONFIG_PATH = Path.home() / ".offline_music_player.json"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"

enable_per_monitor_dpi_awareness()
SUPPORTED_EXTS: Final[set[str]] = {".mp3", ".wav", ".ogg", ".flac", ".m4a"}
IMPORT_TEMP_EXTS: Final[set[str]] = {".part", ".ytdl", ".webm", ".m4a", ".opus", ".tmp", ".temp"}
IMPORT_DIR: Final[Path] = Path.home() / "Music" / "spotDL"
MAX_RECENT_TRACKS: Final[int] = 15
ALBUM_ART_SIZE: Final[int] = 300
SIDE_PANEL_WIDTH: Final[int] = 330
APP_VERSION: Final[str] = "2.3.1"


@dataclass(slots=True)
class ImportCandidate:
    title: str
    artists: str
    album: str
    duration: str
    url: str
    spotdl_query: str = ""

    @property
    def fallback_query(self) -> str:
        return self.spotdl_query or f"{self.title} {self.artists}".strip() or self.url


class MusicPlayer(tk.Tk):
    POLL_INTERVAL_MS: Final[int] = 200
    SEARCH_REFRESH_DELAY_MS: Final[int] = 125

    def __init__(self) -> None:
        super().__init__()
        self._configure_logging()
        self._load_config()
        self._init_playback_controller()
        self._init_state()
        self._setup_style()
        self._setup_ui()
        self._state_unsubscribe = self.controller.subscribe_state(self._on_playback_state)
        self._position_unsubscribe = self.controller.subscribe_position(self._on_playback_position)
        self._failure_unsubscribe = self.controller.subscribe_failures(self._on_playback_failure)
        self._bind_shortcuts()
        if self.widget_manager.get_settings(OVERLAY_ID)["visible"]:
            self._set_overlay_visible(True)
        if self.widget_manager.get_settings(LYRICS_WIDGET_ID)["visible"]:
            self._set_desktop_lyrics_visible(True)
        for widget_id, record in self.widget_manager.export_config()["instances"].items():
            if isinstance(record, dict) and record.get("type") == "desktop_artwork" and record.get("visible") is True:
                self._set_desktop_artwork_visible(True, widget_id)
            elif isinstance(record, dict) and record.get("type") == "desktop_controls" and record.get("visible") is True:
                self._set_desktop_controls_visible(True, widget_id)
            elif isinstance(record, dict) and record.get("type") == "desktop_metadata" and record.get("visible") is True:
                self._set_desktop_metadata_visible(True, widget_id)
        self.poll_job: Optional[str] = self.after(self.POLL_INTERVAL_MS, self._poll_pygame)
        self.restore_job: Optional[str] = self.after(250, self._restore_last_playlist_if_available)

    def _configure_logging(self) -> None:
        logging.basicConfig(format=LOG_FORMAT, level=logging.INFO)

    def _load_config(self) -> None:
        self.config_data: dict[str, object] = {}
        self.last_dir: Optional[Path] = None
        self._loaded_legacy_config = False

        config_to_read = CONFIG_PATH if CONFIG_PATH.exists() else LEGACY_CONFIG_PATH
        self._loaded_legacy_config = config_to_read == LEGACY_CONFIG_PATH and config_to_read.exists()

        try:
            if config_to_read.exists():
                raw = json.loads(config_to_read.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.config_data = raw

                maybe_dir = self.config_data.get("last_dir")
                if isinstance(maybe_dir, str) and maybe_dir:
                    candidate = Path(maybe_dir)
                    if candidate.exists():
                        self.last_dir = candidate
        except Exception as err:
            logging.warning("Could not load config: %s", err)
            self.config_data = {}

    def _save_config(self) -> None:
        try:
            config = {
                **self.config_data,
                "version": APP_VERSION,
                "last_dir": str(self.last_dir) if self.last_dir else "",
                "last_playlist": [str(track.path) for track in self.tracks],
                "library_folders": [str(folder) for folder in self.library_folders],
                "excluded_paths": sorted(self.excluded_paths),
                "favorites": sorted(self.favorite_paths),
                "recent_tracks": self.recent_paths[:MAX_RECENT_TRACKS],
                "volume": self.controller.snapshot().volume,
                "muted_volume_backup": self.controller.snapshot().muted_volume_backup,
                "is_muted": self.controller.snapshot().is_muted,
                "shuffle_enabled": self.controller.snapshot().shuffle_enabled,
                "repeat_mode": self.controller.snapshot().repeat_mode,
                "show_favorites_only": bool(self.show_favorites_only_var.get()) if hasattr(self, "show_favorites_only_var") else False,
                "overlay_visible": bool(self.overlay_visible_var.get()) if hasattr(self, "overlay_visible_var") else False,
                "overlay_layout": self._overlay_layout,
                "widgets": self.widget_manager.export_config(),
                "lyric_offsets": self._lyric_offsets,
            }

            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
            temporary_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
            os.replace(temporary_path, CONFIG_PATH)
            self._loaded_legacy_config = False
        except Exception as err:
            logging.warning("Could not save config: %s", err)
            try:
                temporary_path = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
                if temporary_path.exists():
                    temporary_path.unlink()
            except OSError:
                pass

    def _schedule_config_save(self, delay_ms: int = 700) -> None:
        if self.shutting_down:
            return
        if self.config_save_job is not None:
            try:
                self.after_cancel(self.config_save_job)
            except tk.TclError:
                pass
        self.config_save_job = self.after(delay_ms, self._run_scheduled_config_save)

    def _run_scheduled_config_save(self) -> None:
        self.config_save_job = None
        self._save_config()

    def _init_playback_controller(self) -> None:
        raw_backup = self.config_data.get("muted_volume_backup", self._initial_volume() or 0.7)
        try:
            backup = max(0.01, min(1.0, float(raw_backup)))
        except (TypeError, ValueError):
            backup = 0.7
        try:
            repeat = int(self.config_data.get("repeat_mode", RepeatMode.OFF))
        except (TypeError, ValueError):
            repeat = RepeatMode.OFF
        self.controller = PlaybackController(
            PygameMusicBackend(), volume=self._initial_volume(), muted_volume_backup=backup,
            is_muted=bool(self.config_data.get("is_muted", False)),
            shuffle_enabled=bool(self.config_data.get("shuffle_enabled", False)), repeat_mode=repeat,
        )
        self.controller.start()

    @property
    def tracks(self) -> tuple[TrackInfo, ...]:
        return self.controller.tracks

    @property
    def current_index(self) -> int:
        return self.controller.snapshot().current_index

    @property
    def is_paused(self) -> bool:
        return self.controller.snapshot().status == "paused"

    @property
    def shuffle_enabled(self) -> bool:
        return self.controller.snapshot().shuffle_enabled

    @property
    def repeat_mode(self) -> int:
        return self.controller.snapshot().repeat_mode

    def _initial_volume(self) -> float:
        raw = self.config_data.get("volume", 0.7)
        if isinstance(raw, (int, float, str)):
            try:
                return max(0.0, min(1.0, float(raw)))
            except ValueError:
                pass
        return 0.7

    def _init_state(self) -> None:
        self.filtered_indices: list[int] = []
        self.visible_positions: dict[int, int] = {}
        self.scan_queue: queue.Queue[tuple[int, str, list[TrackInfo]]] = queue.Queue()
        self.scan_job_queue: queue.Queue[tuple[Any, tuple[Any, ...]] | None] = queue.Queue()
        self.scan_job_thread = threading.Thread(target=self._scan_job_loop, daemon=True, name="music-scan")
        self.scan_job_thread.start()
        self.playlist_epoch = 0
        self.startup_restore_allowed = True

        self.artwork = ArtworkService()
        self.waveforms = WaveformService()
        self.lyrics = LyricsService()
        self.overlay: Optional[DesktopOverlay] = None
        self.desktop_lyrics: Optional[DesktopLyrics] = None
        self.desktop_artwork: Optional[DesktopArtwork] = None
        self.desktop_controls: Optional[DesktopControls] = None
        self.desktop_metadata: Optional[DesktopMetadata] = None
        self.widget_manager = WidgetManager(self.config_data, self._schedule_config_save)
        self._overlay_layout = self.widget_manager.overlay_layout()
        raw_offsets = self.config_data.get("lyric_offsets", {})
        self._lyric_offsets: dict[str, float] = dict(raw_offsets) if isinstance(raw_offsets, dict) else {}
        self._main_art_request: int | None = None
        self.album_art_request_id = 0

        self.preview_index: Optional[int] = None
        self.is_seeking: bool = False
        self.album_art: Optional[object] = None
        self._last_playback_generation = -1
        self._last_queue_revision = -1

        favorites = self.config_data.get("favorites", [])
        self.favorite_paths: set[str] = set(str(p) for p in favorites) if isinstance(favorites, list) else set()

        recent = self.config_data.get("recent_tracks", [])
        self.recent_paths: list[str] = [str(p) for p in recent] if isinstance(recent, list) else []
        self.pending_import_highlight_paths: list[str] = []

        raw_folders = self.config_data.get("library_folders", [])
        self.library_folders: list[Path] = []
        if isinstance(raw_folders, list):
            for raw_folder in raw_folders:
                if isinstance(raw_folder, str):
                    folder = Path(raw_folder)
                    if not any(self._same_path(folder, current) for current in self.library_folders):
                        self.library_folders.append(folder)

        raw_excluded = self.config_data.get("excluded_paths", [])
        self.excluded_paths: set[str] = set(str(p) for p in raw_excluded) if isinstance(raw_excluded, list) else set()

        self.config_save_job: Optional[str] = None
        self.playlist_refresh_job: Optional[str] = None
        self.status_message_until = 0.0
        self.status_message_job: Optional[str] = None
        self.status_is_activity = False

        self.import_window: Optional[tk.Toplevel] = None
        self.import_active_process: Optional[subprocess.Popen[bytes]] = None
        self.shutting_down = False

    def _setup_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        dark_bg = "#2e2e2e"
        mid_bg = "#444444"
        light_fg = "#ffffff"

        style.configure("TFrame", background=dark_bg)
        style.configure("TLabel", background=dark_bg, foreground=light_fg)
        style.configure("TCheckbutton", background=dark_bg, foreground=light_fg)
        style.configure("TButton", background=mid_bg, foreground=light_fg, borderwidth=0, padding=5)
        style.map(
            "TButton",
            background=[("active", "#555555"), ("disabled", "#333333")],
            foreground=[("disabled", "#888888")],
        )
        style.configure("Horizontal.TScale", background=dark_bg)
        style.configure("Vertical.TScrollbar", background=dark_bg, troughcolor=dark_bg, arrowcolor=light_fg)

        self.option_add("*Listbox.background", "#1e1e1e")
        self.option_add("*Listbox.foreground", "#cfcfcf")
        self.option_add("*Listbox.selectBackground", "#555555")
        self.option_add("*Listbox.selectForeground", "#ffffff")

    def _setup_ui(self) -> None:
        self.title(f"Offline Music Player v{APP_VERSION}")
        self.geometry("1040x640")
        self.minsize(760, 470)
        self.configure(bg="#2e2e2e")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.volume_var = tk.DoubleVar(value=self._initial_volume())
        self.show_favorites_only_var = tk.BooleanVar(value=bool(self.config_data.get("show_favorites_only", False)))
        self.overlay_visible_var = tk.BooleanVar(value=False)
        self.desktop_lyrics_visible_var = tk.BooleanVar(value=False)
        self.desktop_artwork_visible_var = tk.BooleanVar(value=False)
        self.desktop_controls_visible_var = tk.BooleanVar(value=False)
        self.desktop_metadata_visible_var = tk.BooleanVar(value=False)

        self._build_menu()
        self._build_main_frames()
        self._build_controls()
        self._build_status_bar()
        self._update_status_bar()
        self._update_now_playing_panel(None)

    def _build_menu(self) -> None:
        menubar = tk.Menu(self, bg="#333333", fg="#ffffff", activebackground="#555555", activeforeground="#ffffff")

        file_menu = self._dark_menu(menubar)
        file_menu.add_command(label="Load Folder...", command=self._load_folder_replace, accelerator="Ctrl+O")
        file_menu.add_command(label="Add Folder...", command=self._add_folder, accelerator="Ctrl+Shift+O")
        file_menu.add_command(label="Add Files...", command=self._add_files, accelerator="Ctrl+Shift+A")
        file_menu.add_separator()
        file_menu.add_command(label="Import from Spotify/YouTube Music...", command=self._show_import_dialog, accelerator="Ctrl+I")
        file_menu.add_command(label="Open Import Folder", command=self._open_import_folder)
        file_menu.add_separator()
        file_menu.add_command(label="Save Playlist...", command=self._save_playlist, accelerator="Ctrl+S")
        file_menu.add_command(label="Load Playlist...", command=self._load_playlist)
        file_menu.add_command(label="Clear Playlist", command=self._clear_playlist)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        sort_menu = self._dark_menu(menubar)
        sort_menu.add_command(label="By File Name", command=lambda: self._sort_playlist("filename"))
        sort_menu.add_command(label="By Artist", command=lambda: self._sort_playlist("artist"))
        sort_menu.add_command(label="By Title", command=lambda: self._sort_playlist("title"))
        sort_menu.add_command(label="By Album", command=lambda: self._sort_playlist("album"))
        sort_menu.add_command(label="By Duration", command=lambda: self._sort_playlist("duration"))
        menubar.add_cascade(label="Sort", menu=sort_menu)

        playback_menu = self._dark_menu(menubar)
        playback_menu.add_command(label="Play/Pause", command=self._toggle_playback, accelerator="Space")
        playback_menu.add_command(label="Previous", command=self._prev_track, accelerator="Left")
        playback_menu.add_command(label="Next", command=self._next_track, accelerator="Right")
        playback_menu.add_separator()
        playback_menu.add_command(label="Toggle Shuffle", command=self._toggle_shuffle, accelerator="S")
        playback_menu.add_command(label="Cycle Repeat", command=self._cycle_repeat, accelerator="R")
        playback_menu.add_command(label="Toggle Favorite", command=self._toggle_favorite_current_or_selected, accelerator="F")
        playback_menu.add_separator()
        playback_menu.add_command(label="Volume Up", command=lambda: self._adjust_volume(+0.05), accelerator="Up")
        playback_menu.add_command(label="Volume Down", command=lambda: self._adjust_volume(-0.05), accelerator="Down")
        playback_menu.add_command(label="Mute/Unmute", command=self._toggle_mute, accelerator="M")
        menubar.add_cascade(label="Playback", menu=playback_menu)

        view_menu = self._dark_menu(menubar)
        view_menu.add_checkbutton(
            label="Show Favorites Only",
            variable=self.show_favorites_only_var,
            command=self._favorites_filter_changed,
        )
        view_menu.add_command(label="Focus Search", command=self._focus_search, accelerator="Ctrl+F")
        view_menu.add_command(label="Clear Search", command=self._clear_search, accelerator="Esc")
        view_menu.add_separator()
        view_menu.add_checkbutton(
            label="Show Desktop Overlay", variable=self.overlay_visible_var,
            command=lambda: self._set_overlay_visible(bool(self.overlay_visible_var.get())),
        )
        view_menu.add_checkbutton(
            label="Show Desktop Lyrics", variable=self.desktop_lyrics_visible_var,
            command=lambda: self._set_desktop_lyrics_visible(bool(self.desktop_lyrics_visible_var.get())),
        )
        view_menu.add_checkbutton(
            label="Show Desktop Artwork", variable=self.desktop_artwork_visible_var,
            command=lambda: self._set_desktop_artwork_visible(bool(self.desktop_artwork_visible_var.get())),
        )
        view_menu.add_command(label="Reset Desktop Artwork Placement", command=self._reset_desktop_artwork_placement)
        view_menu.add_checkbutton(
            label="Show Desktop Controls", variable=self.desktop_controls_visible_var,
            command=lambda: self._set_desktop_controls_visible(bool(self.desktop_controls_visible_var.get())),
        )
        view_menu.add_command(label="Reset Desktop Controls Placement", command=self._reset_desktop_controls_placement)
        view_menu.add_checkbutton(
            label="Show Desktop Metadata", variable=self.desktop_metadata_visible_var,
            command=lambda: self._set_desktop_metadata_visible(bool(self.desktop_metadata_visible_var.get())),
        )
        view_menu.add_command(label="Reset Desktop Metadata Placement", command=self._reset_desktop_metadata_placement)
        menubar.add_cascade(label="View", menu=view_menu)

        self.recent_menu = self._dark_menu(menubar)
        self.recent_menu.configure(postcommand=self._rebuild_recent_menu)
        menubar.add_cascade(label="Recent", menu=self.recent_menu)

        help_menu = self._dark_menu(menubar)
        help_menu.add_command(label="Keyboard Shortcuts", command=self._show_shortcuts)
        help_menu.add_command(label="About", command=self._show_about)
        menubar.add_cascade(label="Help", menu=help_menu)

        self.config(menu=menubar)

    def _dark_menu(self, parent: tk.Misc) -> tk.Menu:
        return tk.Menu(
            parent,
            tearoff=0,
            bg="#2e2e2e",
            fg="#ffffff",
            activebackground="#555555",
            activeforeground="#ffffff",
        )

    def _set_overlay_visible(self, visible: bool) -> None:
        if self.shutting_down:
            return
        self.overlay_visible_var.set(visible)
        if visible:
            # Preserve callers that explicitly close/reset the legacy overlay handle.
            if self.overlay is None and self.widget_manager.get_widget(OVERLAY_ID) is not None:
                self.widget_manager.unregister(OVERLAY_ID)
                self.widget_manager.update_overlay_layout(self._overlay_layout)
            if self.widget_manager.get_widget(OVERLAY_ID) is None:
                self.overlay = DesktopOverlay(
                    self, self.controller, self.artwork, self.waveforms, self.lyrics,
                    on_hide=lambda: self._set_overlay_visible(False),
                    initial_layout=self.widget_manager.overlay_layout(),
                    on_layout_changed=self._overlay_layout_changed,
                    initial_lyric_offsets=self._lyric_offsets,
                    on_lyric_offsets_changed=self._lyric_offsets_changed,
                )
                self.widget_manager.register(OVERLAY_ID, self.overlay)
            self.widget_manager.show(OVERLAY_ID)
        else:
            self.widget_manager.hide(OVERLAY_ID)
        self._schedule_config_save()

    def _overlay_layout_changed(self, layout: dict[str, object]) -> None:
        self.widget_manager.update_overlay_layout(layout)
        self._overlay_layout = self.widget_manager.overlay_layout()
        self._schedule_config_save()

    def _lyric_offsets_changed(self, offsets: dict[str, float]) -> None:
        self._lyric_offsets = dict(offsets)
        if self.overlay is not None:
            self.overlay.apply_lyric_offsets(offsets)
        for widget_id, record in self.widget_manager.export_config()["instances"].items():
            if isinstance(record, dict) and record.get("type") == "desktop_lyrics":
                widget = self.widget_manager.get_widget(widget_id)
                if widget is not None:
                    widget.apply_lyric_offsets(offsets)
        self._schedule_config_save()

    def _set_desktop_lyrics_visible(self, visible: bool, widget_id: str = LYRICS_WIDGET_ID) -> None:
        if self.shutting_down:
            return
        if widget_id == LYRICS_WIDGET_ID:
            self.desktop_lyrics_visible_var.set(visible)
        if visible:
            widget = self.widget_manager.get_widget(widget_id)
            if widget is None:
                widget = DesktopLyrics(self, widget_id, self.widget_manager, self.controller,
                                       self.lyrics, self._lyric_offsets, self._lyric_offsets_changed,
                                       lambda: self._set_desktop_lyrics_visible(False, widget_id))
                self.widget_manager.register(widget_id, widget, "desktop_lyrics")
            if widget_id == LYRICS_WIDGET_ID:
                self.desktop_lyrics = widget
            self.widget_manager.show(widget_id)
        else:
            self.widget_manager.hide(widget_id)
        self._schedule_config_save()

    def _reset_desktop_artwork_placement(self) -> None:
        self._set_desktop_artwork_visible(True)
        if self.desktop_artwork is not None:
            self.desktop_artwork.reset_placement()

    def _set_desktop_artwork_visible(self, visible: bool, widget_id: str = ARTWORK_WIDGET_ID) -> None:
        if self.shutting_down:
            return
        if widget_id == ARTWORK_WIDGET_ID:
            self.desktop_artwork_visible_var.set(visible)
        if visible:
            widget = self.widget_manager.get_widget(widget_id)
            if widget is None:
                widget = DesktopArtwork(self, widget_id, self.widget_manager, self.controller,
                                        self.artwork, lambda: self._set_desktop_artwork_visible(False, widget_id))
                self.widget_manager.register(widget_id, widget, "desktop_artwork")
            if widget_id == ARTWORK_WIDGET_ID:
                self.desktop_artwork = widget
            self.widget_manager.show(widget_id)
        else:
            self.widget_manager.hide(widget_id)
        self._schedule_config_save()

    def _reset_desktop_controls_placement(self) -> None:
        self._set_desktop_controls_visible(True)
        if self.desktop_controls is not None:
            self.desktop_controls.reset_placement()

    def _set_desktop_controls_visible(self, visible: bool, widget_id: str = CONTROLS_WIDGET_ID) -> None:
        if self.shutting_down:
            return
        if widget_id == CONTROLS_WIDGET_ID:
            self.desktop_controls_visible_var.set(visible)
        if visible:
            widget = self.widget_manager.get_widget(widget_id)
            if widget is None:
                widget = DesktopControls(self, widget_id, self.widget_manager, self.controller,
                                         lambda: self._set_desktop_controls_visible(False, widget_id))
                self.widget_manager.register(widget_id, widget, "desktop_controls")
            if widget_id == CONTROLS_WIDGET_ID:
                self.desktop_controls = widget
            self.widget_manager.show(widget_id)
        else:
            self.widget_manager.hide(widget_id)
        self._schedule_config_save()

    def _reset_desktop_metadata_placement(self) -> None:
        self._set_desktop_metadata_visible(True)
        if self.desktop_metadata is not None:
            self.desktop_metadata.reset_placement()

    def _set_desktop_metadata_visible(self, visible: bool, widget_id: str = METADATA_WIDGET_ID) -> None:
        if self.shutting_down:
            return
        if widget_id == METADATA_WIDGET_ID:
            self.desktop_metadata_visible_var.set(visible)
        if visible:
            widget = self.widget_manager.get_widget(widget_id)
            if widget is None:
                widget = DesktopMetadata(self, widget_id, self.widget_manager, self.controller,
                                         lambda: self._set_desktop_metadata_visible(False, widget_id))
                self.widget_manager.register(widget_id, widget, "desktop_metadata")
            if widget_id == METADATA_WIDGET_ID:
                self.desktop_metadata = widget
            self.widget_manager.show(widget_id)
        else:
            self.widget_manager.hide(widget_id)
        self._schedule_config_save()

    def _build_main_frames(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        filter_frame = ttk.Frame(self)
        filter_frame.grid(row=0, column=0, sticky="ew", padx=8, pady=(6, 4))
        filter_frame.columnconfigure(1, weight=1)

        ttk.Label(filter_frame, text="Search:").grid(row=0, column=0, sticky="w")
        self.search_var = tk.StringVar()
        self.filter_entry = ttk.Entry(filter_frame, textvariable=self.search_var)
        self.filter_entry.grid(row=0, column=1, sticky="ew", padx=(4, 8))
        self.search_var.trace_add("write", self._schedule_playlist_refresh)

        self.favorites_check = ttk.Checkbutton(
            filter_frame,
            text="Favorites only",
            variable=self.show_favorites_only_var,
            command=self._favorites_filter_changed,
        )
        self.favorites_check.grid(row=0, column=2, sticky="e")

        content_frame = ttk.Frame(self)
        content_frame.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 4))
        content_frame.columnconfigure(0, weight=1)
        content_frame.columnconfigure(1, minsize=SIDE_PANEL_WIDTH)
        content_frame.rowconfigure(0, weight=1)

        listbox_frame = ttk.Frame(content_frame)
        listbox_frame.grid(row=0, column=0, sticky="nsew")
        listbox_frame.columnconfigure(0, weight=1)
        listbox_frame.rowconfigure(0, weight=1)

        self.listbox = tk.Listbox(
            listbox_frame,
            font=("Consolas", 10),
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
        )
        self.listbox.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(listbox_frame, orient="vertical", command=self.listbox.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.listbox.configure(yscrollcommand=scrollbar.set)

        self.listbox.bind("<Double-1>", lambda _event: self._play_selected())
        self.listbox.bind("<Button-3>", self._show_context_menu)
        self.listbox.bind("<<ListboxSelect>>", lambda _event: self._preview_selected_track())

        side_panel = ttk.Frame(content_frame)
        side_panel.grid(row=0, column=1, sticky="nsew", padx=(10, 0))
        side_panel.columnconfigure(0, minsize=SIDE_PANEL_WIDTH, weight=1)

        self.art_frame = tk.Frame(
            side_panel,
            bg="#202020",
            width=ALBUM_ART_SIZE,
            height=ALBUM_ART_SIZE,
            relief="flat",
        )
        self.art_frame.grid(row=0, column=0, sticky="n", pady=(0, 10))
        self.art_frame.grid_propagate(False)

        self.art_label = tk.Label(
            self.art_frame,
            bg="#202020",
            fg="#cfcfcf",
            text="No album art",
            relief="flat",
            anchor="center",
            justify="center",
        )
        self.art_label.place(relx=0.5, rely=0.5, anchor="center")
        self.art_label.bind("<Double-1>", lambda _event: self._open_current_location())

        self.now_heading_var = tk.StringVar(value="Selected Track")
        self.now_title_var = tk.StringVar()
        self.now_artist_var = tk.StringVar()
        self.now_album_var = tk.StringVar()
        self.now_duration_var = tk.StringVar()
        self.now_path_var = tk.StringVar()

        self._metadata_label(side_panel, self.now_heading_var, self.now_title_var, 1, bold=True)
        self._metadata_label(side_panel, "Artist", self.now_artist_var, 2)
        self._metadata_label(side_panel, "Album", self.now_album_var, 3)
        self._metadata_label(side_panel, "Duration", self.now_duration_var, 4)
        self._metadata_label(side_panel, "File", self.now_path_var, 5)

        self.ctx_menu = self._create_context_menu()

    def _metadata_label(
        self,
        parent: ttk.Frame,
        title: str | tk.StringVar,
        variable: tk.StringVar,
        row: int,
        bold: bool = False,
    ) -> None:
        if isinstance(title, tk.StringVar):
            ttk.Label(parent, textvariable=title).grid(row=row * 2 - 1, column=0, sticky="w", pady=(4, 0))
        else:
            ttk.Label(parent, text=f"{title}:").grid(row=row * 2 - 1, column=0, sticky="w", pady=(4, 0))
        font = ("Segoe UI", 10, "bold") if bold else ("Segoe UI", 9)
        label = tk.Label(
            parent,
            textvariable=variable,
            bg="#2e2e2e",
            fg="#ffffff" if bold else "#cfcfcf",
            anchor="w",
            justify="left",
            wraplength=SIDE_PANEL_WIDTH - 20,
            font=font,
        )
        label.grid(row=row * 2, column=0, sticky="ew")

    def _build_controls(self) -> None:
        control_frame = ttk.Frame(self)
        control_frame.grid(row=2, column=0, pady=(5, 2))

        for text, cmd in [
            ("Prev", self._prev_track),
            ("Play/Pause", self._toggle_playback),
            ("Stop", self._stop_playback),
            ("Next", self._next_track),
        ]:
            ttk.Button(control_frame, text=text, command=cmd, width=12).pack(side="left", padx=4)

        self.favorite_button = ttk.Button(control_frame, text="☆ Favorite", command=self._toggle_favorite_current_or_selected, width=12)
        self.favorite_button.pack(side="left", padx=(12, 4))

        toggle_frame = ttk.Frame(self)
        toggle_frame.grid(row=3, column=0, pady=(0, 4))

        self.shuffle_button = ttk.Button(
            toggle_frame,
            text=f"Shuffle: {'On' if self.shuffle_enabled else 'Off'}",
            command=self._toggle_shuffle,
            width=14,
        )
        self.shuffle_button.pack(side="left", padx=6)

        self.repeat_button = ttk.Button(toggle_frame, text=RepeatMode.label(self.repeat_mode), command=self._cycle_repeat, width=14)
        self.repeat_button.pack(side="left", padx=6)

        ttk.Label(toggle_frame, text="Volume:").pack(side="left", padx=(20, 4))
        self.volume_scale = ttk.Scale(toggle_frame, from_=0, to=1, orient="horizontal", variable=self.volume_var, command=self._set_volume_from_slider)
        self.volume_scale.pack(side="left", padx=4, ipadx=35)
        self.volume_label = ttk.Label(toggle_frame, text="70%", width=5)
        self.volume_label.pack(side="left", padx=(2, 6))
        self.mute_button = ttk.Button(toggle_frame, text="Mute", command=self._toggle_mute, width=8)
        self.mute_button.pack(side="left", padx=4)

        progress_frame = ttk.Frame(self)
        progress_frame.grid(row=4, column=0, sticky="ew", pady=6, padx=8)
        progress_frame.columnconfigure(1, weight=1)

        self.elapsed_label = ttk.Label(progress_frame, text="00:00", width=6)
        self.elapsed_label.grid(row=0, column=0, sticky="w")

        self.progress = ttk.Scale(progress_frame, from_=0, to=100, orient="horizontal", command=self._preview_seek)
        self.progress.grid(row=0, column=1, sticky="ew", padx=6)
        self.progress.bind("<ButtonPress-1>", self._begin_seek)
        self.progress.bind("<ButtonRelease-1>", self._seek_track)

        self.remaining_label = ttk.Label(progress_frame, text="-00:00", width=7)
        self.remaining_label.grid(row=0, column=2, sticky="e")

    def _build_status_bar(self) -> None:
        self.status_var = tk.StringVar(value="Ready")
        status = tk.Label(self, textvariable=self.status_var, bg="#1f1f1f", fg="#cfcfcf", anchor="w", padx=8)
        status.grid(row=5, column=0, sticky="ew")

    def _create_context_menu(self) -> tk.Menu:
        menu = self._dark_menu(self)
        menu.add_command(label="Play", command=self._play_selected)
        menu.add_command(label="Toggle Favorite", command=self._toggle_favorite_selected)
        menu.add_separator()
        menu.add_command(label="Open Containing Folder", command=self._open_selected_location)
        menu.add_command(label="Copy File Path", command=self._copy_selected_path)
        menu.add_separator()
        menu.add_command(label="Remove", command=self._remove_selected)
        menu.add_command(label="Move Up", command=self._move_up)
        menu.add_command(label="Move Down", command=self._move_down)
        return menu

    # -----------------------------------------------
    # Shortcuts
    # -----------------------------------------------
    def _bind_shortcuts(self) -> None:
        shortcuts = {
            "<space>": self._toggle_playback,
            "<Left>": self._prev_track,
            "<Right>": self._next_track,
            "<Up>": lambda: self._adjust_volume(+0.05),
            "<Down>": lambda: self._adjust_volume(-0.05),
            "s": self._toggle_shuffle,
            "r": self._cycle_repeat,
            "f": self._toggle_favorite_current_or_selected,
            "m": self._toggle_mute,
            "<Escape>": self._clear_search,
            "<Control-f>": self._focus_search,
            "<Control-o>": self._load_folder_replace,
            "<Control-O>": self._add_folder,
            "<Control-A>": self._add_files,
            "<Control-s>": self._save_playlist,
            "<Control-i>": self._show_import_dialog,
        }
        for key, cmd in shortcuts.items():
            self.bind(key, lambda event, fn=cmd: self._handle_shortcut(event, fn))

    def _handle_shortcut(self, event: tk.Event, callback) -> str | None:
        # Let typing work normally in the search box, except for Ctrl/Escape shortcuts.
        focus = self.focus_get()
        state = event.state if isinstance(event.state, int) else 0
        if focus == self.filter_entry and not (state & 0x4) and event.keysym != "Escape":
            return None
        callback()
        return "break"

    # -----------------------------------------------
    # Spotify / YouTube Music import
    # -----------------------------------------------
    def _show_import_dialog(self) -> None:
        if self.import_window is not None and self.import_window.winfo_exists():
            self.import_window.deiconify()
            self.import_window.lift()
            self.import_window.focus_force()
            return

        window = tk.Toplevel(self)
        self.import_window = window
        window.title("Import from Spotify / YouTube Music")
        window.geometry("820x520")
        window.minsize(680, 430)
        window.configure(bg="#2e2e2e")
        window.transient(self)

        candidates: list[ImportCandidate] = []
        input_var = tk.StringVar()
        cancel_event = threading.Event()
        active_process: dict[str, subprocess.Popen[bytes] | None] = {"process": None}
        dialog_state = {"busy": False, "closing": False}

        container = ttk.Frame(window)
        container.pack(fill="both", expand=True, padx=10, pady=10)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(3, weight=1)

        ttk.Label(
            container,
            text="Paste a Spotify/YouTube Music link, or type a song name to search YouTube Music.",
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))

        warning = tk.Label(
            container,
            text="Only import music you have permission to download/use.",
            bg="#2e2e2e",
            fg="#ffcc66",
            anchor="w",
        )
        warning.grid(row=1, column=0, sticky="ew", pady=(0, 8))

        entry_row = ttk.Frame(container)
        entry_row.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        entry_row.columnconfigure(0, weight=1)

        input_entry = ttk.Entry(entry_row, textvariable=input_var)
        input_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        input_entry.focus_set()

        search_button = ttk.Button(entry_row, text="Search", command=lambda: search())
        search_button.grid(row=0, column=1, padx=3)

        direct_button = ttk.Button(entry_row, text="Import Direct", command=lambda: import_direct())
        direct_button.grid(row=0, column=2, padx=3)

        results_frame = ttk.Frame(container)
        results_frame.grid(row=3, column=0, sticky="nsew")
        results_frame.columnconfigure(0, weight=1)
        results_frame.rowconfigure(0, weight=1)

        columns = ("title", "artists", "album", "duration")
        tree = ttk.Treeview(results_frame, columns=columns, show="headings", height=8)
        tree.heading("title", text="Title")
        tree.heading("artists", text="Artist(s)")
        tree.heading("album", text="Album")
        tree.heading("duration", text="Duration")
        tree.column("title", width=260, anchor="w")
        tree.column("artists", width=210, anchor="w")
        tree.column("album", width=210, anchor="w")
        tree.column("duration", width=80, anchor="center")
        tree.grid(row=0, column=0, sticky="nsew")

        tree_scroll = ttk.Scrollbar(results_frame, orient="vertical", command=tree.yview)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        tree.configure(yscrollcommand=tree_scroll.set)

        bottom_row = ttk.Frame(container)
        bottom_row.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        bottom_row.columnconfigure(0, weight=1)

        import_selected_button = ttk.Button(bottom_row, text="Import Selected Result", command=lambda: import_selected())
        import_selected_button.grid(row=0, column=0, sticky="w")

        cancel_button = ttk.Button(bottom_row, text="Cancel Import", command=lambda: cancel_import(False), state="disabled")
        cancel_button.grid(row=0, column=1, sticky="e", padx=(6, 0))

        open_folder_button = ttk.Button(bottom_row, text="Open Import Folder", command=self._open_import_folder)
        open_folder_button.grid(row=0, column=2, sticky="e", padx=(6, 0))

        progress_var = tk.DoubleVar(value=0.0)
        progress_status_var = tk.StringVar(value="Idle")

        progress_frame = ttk.Frame(container)
        progress_frame.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        progress_frame.columnconfigure(1, weight=1)

        ttk.Label(progress_frame, text="Download:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        progress_bar = ttk.Progressbar(progress_frame, variable=progress_var, maximum=100, mode="determinate")
        progress_bar.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        ttk.Label(progress_frame, textvariable=progress_status_var, width=22).grid(row=0, column=2, sticky="e")

        log_box = tk.Text(
            container,
            height=7,
            bg="#1e1e1e",
            fg="#cfcfcf",
            insertbackground="#ffffff",
            wrap="word",
            state="disabled",
            relief="flat",
        )
        log_box.grid(row=6, column=0, sticky="ew", pady=(8, 0))

        def window_exists() -> bool:
            try:
                return bool(window.winfo_exists())
            except tk.TclError:
                return False

        def set_busy(is_busy: bool) -> None:
            dialog_state["busy"] = is_busy
            if not window_exists():
                return
            state = "disabled" if is_busy else "normal"
            search_button.config(state=state)
            direct_button.config(state=state)
            import_selected_button.config(state=state)
            open_folder_button.config(state=state)
            cancel_button.config(state="normal" if is_busy else "disabled")

        def destroy_window() -> None:
            process = active_process.get("process")
            if process is not None and process.poll() is None:
                return
            active_process["process"] = None
            if window_exists():
                window.destroy()
            if self.import_window is window:
                self.import_window = None

        def wait_then_destroy() -> None:
            process = active_process.get("process")
            if process is not None and process.poll() is None:
                if window_exists():
                    window.after(100, wait_then_destroy)
                return
            destroy_window()

        def cancel_import(close_after: bool) -> None:
            if close_after:
                dialog_state["closing"] = True
            cancel_event.set()
            process = active_process.get("process")
            if process is not None and process.poll() is None:
                self._terminate_process_tree(process)
            if window_exists():
                self._set_import_progress(progress_bar, progress_var, progress_status_var, None, "Canceling...")
                self._append_import_log(log_box, "Cancel requested. Waiting for spotDL to stop...")
            if close_after:
                wait_then_destroy()

        def on_window_close() -> None:
            if dialog_state["busy"]:
                if not messagebox.askyesno(
                    "Cancel import?",
                    "An import or search is still running. Cancel it and close this window?",
                    parent=window,
                ):
                    return
                cancel_import(True)
            else:
                dialog_state["closing"] = True
                destroy_window()

        def search() -> None:
            query = input_var.get().strip()
            if not query:
                messagebox.showinfo("Search", "Type a song name first.", parent=window)
                return
            if self._looks_like_music_url(query):
                self._append_import_log(log_box, "That looks like a link. Use Import Direct.")
                return
            cancel_event.clear()
            set_busy(True)
            self._append_import_log(log_box, f"Searching YouTube Music for: {query}")
            tree.delete(*tree.get_children())
            candidates.clear()

            def worker() -> None:
                try:
                    found = self._search_ytmusic_candidates(query, limit=10)
                except Exception as err:
                    if not self.shutting_down:
                        try:
                            self.after(0, lambda err=err: search_failed(err))
                        except RuntimeError:
                            pass
                    return
                if not self.shutting_down:
                    try:
                        self.after(0, lambda: search_finished(found))
                    except RuntimeError:
                        pass

            def search_finished(found: list[ImportCandidate]) -> None:
                if dialog_state["closing"] or not window_exists():
                    return
                if cancel_event.is_set():
                    set_busy(False)
                    self._set_import_progress(progress_bar, progress_var, progress_status_var, 0.0, "Canceled", is_real=True)
                    self._append_import_log(log_box, "Search canceled.")
                    return
                set_busy(False)
                candidates.extend(found)
                for idx, item in enumerate(candidates):
                    tree.insert("", tk.END, iid=str(idx), values=(item.title, item.artists, item.album, item.duration))
                if candidates:
                    tree.selection_set("0")
                    tree.focus("0")
                    self._append_import_log(log_box, f"Found {len(candidates)} result(s). Select the correct one, then click Import Selected Result.")
                else:
                    self._append_import_log(log_box, "No song results found.")

            def search_failed(err: Exception) -> None:
                if dialog_state["closing"] or not window_exists():
                    return
                set_busy(False)
                self._append_import_log(log_box, f"Search failed: {err}")
                messagebox.showerror("Search failed", str(err), parent=window)

            threading.Thread(target=worker, daemon=True).start()

        def confirm_duplicates(names: list[str]) -> bool:
            if not names:
                return True
            duplicate_text = "\n".join(f"• {name}" for name in names)
            return messagebox.askyesno(
                "Possible duplicate",
                "This looks like it may already be in your library/import folder:\n\n"
                f"{duplicate_text}\n\nDownload it anyway?",
                parent=window,
            )

        def begin_direct_import(text: str) -> None:
            if dialog_state["closing"] or not window_exists():
                return
            possible_duplicates = self._find_possible_duplicate_query(text, limit=5)
            if possible_duplicates and not confirm_duplicates(possible_duplicates):
                self._append_import_log(log_box, "Import canceled because a possible duplicate was found.")
                return
            self._start_spotdl_import(
                text,
                parent=window,
                log_widget=log_box,
                set_busy=set_busy,
                progress_var=progress_var,
                progress_bar=progress_bar,
                progress_status_var=progress_status_var,
                cancel_event=cancel_event,
                active_process=active_process,
                dialog_closing=lambda: bool(dialog_state["closing"]),
            )

        def import_direct() -> None:
            text = input_var.get().strip()
            if not text:
                messagebox.showinfo("Import Direct", "Paste a Spotify/YouTube Music link or type a song first.", parent=window)
                return
            if not self._looks_like_music_url(text):
                if not messagebox.askyesno(
                    "Import text directly?",
                    "This does not look like a link. spotDL will choose the match automatically. Continue?",
                    parent=window,
                ):
                    return
                begin_direct_import(text)
                return

            if not self._is_youtube_music_url(text):
                # Spotify metadata cannot be resolved without credentials. spotDL
                # still avoids adding the same output path twice after download.
                begin_direct_import(text)
                return

            cancel_event.clear()
            set_busy(True)
            self._append_import_log(log_box, "Checking the direct YouTube link for duplicates...")

            def resolve_worker() -> None:
                candidate: Optional[ImportCandidate] = None
                try:
                    candidate = self._candidate_from_youtube_url(text)
                except Exception as err:
                    logging.debug("Could not inspect direct YouTube link: %s", err)
                if self.shutting_down:
                    return
                try:
                    self.after(0, lambda: direct_metadata_finished(candidate))
                except (RuntimeError, tk.TclError):
                    pass

            def direct_metadata_finished(candidate: Optional[ImportCandidate]) -> None:
                if dialog_state["closing"] or not window_exists():
                    return
                set_busy(False)
                if cancel_event.is_set():
                    self._append_import_log(log_box, "Direct-link check canceled.")
                    return
                if candidate is not None:
                    duplicates = self._find_possible_duplicate_tracks(candidate.title, candidate.artists, limit=5)
                    if duplicates and not confirm_duplicates(duplicates):
                        self._append_import_log(log_box, "Import canceled because a possible duplicate was found.")
                        return
                begin_direct_import(text)

            threading.Thread(target=resolve_worker, daemon=True).start()

        def import_selected() -> None:
            selected = tree.selection()
            if not selected:
                messagebox.showinfo("Import Selected", "Select a search result first.", parent=window)
                return
            idx = int(selected[0])
            if not (0 <= idx < len(candidates)):
                return
            item = candidates[idx]
            possible_duplicates = self._find_possible_duplicate_tracks(item.title, item.artists, limit=5)
            if possible_duplicates and not confirm_duplicates(possible_duplicates):
                self._append_import_log(log_box, "Import canceled because a possible duplicate was found.")
                return
            self._append_import_log(log_box, f"Selected: {item.title} - {item.artists}")
            self._start_spotdl_import(
                item.url,
                parent=window,
                log_widget=log_box,
                set_busy=set_busy,
                progress_var=progress_var,
                progress_bar=progress_bar,
                progress_status_var=progress_status_var,
                fallback_query=item.fallback_query,
                cancel_event=cancel_event,
                active_process=active_process,
                dialog_closing=lambda: bool(dialog_state["closing"]),
            )

        window.protocol("WM_DELETE_WINDOW", on_window_close)
        input_entry.bind("<Return>", lambda _event: search())
        tree.bind("<Double-1>", lambda _event: import_selected())

    def _search_ytmusic_candidates(self, query: str, limit: int = 10) -> list[ImportCandidate]:
        try:
            from ytmusicapi import YTMusic  # type: ignore
        except ImportError as err:
            raise RuntimeError("ytmusicapi is missing. Run: python -m pip install ytmusicapi") from err

        ytmusic = YTMusic()
        raw_results = ytmusic.search(query, filter="songs", limit=limit)
        candidates: list[ImportCandidate] = []

        for item in raw_results:
            if not isinstance(item, dict):
                continue
            video_id = item.get("videoId")
            title = str(item.get("title") or "").strip()
            if not video_id or not title:
                continue

            artists_raw = item.get("artists") or []
            artists: list[str] = []
            if isinstance(artists_raw, list):
                for artist in artists_raw:
                    if isinstance(artist, dict) and artist.get("name"):
                        artists.append(str(artist["name"]))

            album_raw = item.get("album") or {}
            album = ""
            if isinstance(album_raw, dict) and album_raw.get("name"):
                album = str(album_raw["name"])

            duration = str(item.get("duration") or "")
            display_artists = ", ".join(artists) if artists else "Unknown artist"
            url = f"https://music.youtube.com/watch?v={video_id}"
            candidates.append(
                ImportCandidate(
                    title=title,
                    artists=display_artists,
                    album=album or "Unknown album",
                    duration=duration or "—",
                    url=url,
                    spotdl_query=f"{title} {display_artists}".strip(),
                )
            )

        return candidates

    def _candidate_from_youtube_url(self, url: str) -> Optional[ImportCandidate]:
        video_id = self._extract_youtube_video_id(url)
        if not video_id:
            return None
        try:
            from ytmusicapi import YTMusic  # type: ignore
        except ImportError:
            return None

        song = YTMusic().get_song(video_id)
        if not isinstance(song, dict):
            return None
        details = song.get("videoDetails")
        if not isinstance(details, dict):
            return None
        title = str(details.get("title") or "").strip()
        artist = str(details.get("author") or "").strip()
        if not title:
            return None
        try:
            duration_seconds = int(details.get("lengthSeconds") or 0)
        except (TypeError, ValueError):
            duration_seconds = 0
        return ImportCandidate(
            title=title,
            artists=artist or "Unknown artist",
            album="Unknown album",
            duration=self._format_time(duration_seconds) if duration_seconds else "—",
            url=url,
            spotdl_query=f"{title} {artist}".strip(),
        )

    def _extract_youtube_video_id(self, url: str) -> str:
        try:
            parsed = urlparse(url.strip())
        except ValueError:
            return ""
        host = parsed.netloc.lower().split(":", 1)[0]
        if host.endswith("youtu.be"):
            return parsed.path.strip("/").split("/", 1)[0]
        if host.endswith("youtube.com") or host.endswith("music.youtube.com"):
            values = parse_qs(parsed.query).get("v", [])
            return str(values[0]).strip() if values else ""
        return ""

    def _start_spotdl_import(
        self,
        query_or_url: str,
        parent: tk.Misc,
        log_widget: tk.Text,
        set_busy,
        progress_var: tk.DoubleVar,
        progress_bar: ttk.Progressbar,
        progress_status_var: tk.StringVar,
        fallback_query: str | None = None,
        cancel_event: threading.Event | None = None,
        active_process: dict[str, subprocess.Popen[bytes] | None] | None = None,
        dialog_closing=None,
    ) -> None:
        import_dir = self._ensure_import_dir()
        before_audio_snapshot = self._snapshot_audio_files(import_dir)
        before_all_snapshot = self._snapshot_folder_files(import_dir)
        if cancel_event is None:
            cancel_event = threading.Event()
        else:
            cancel_event.clear()
        if active_process is not None:
            active_process["process"] = None
        set_busy(True)
        self._set_status_message("Importing with spotDL...", activity=True)
        self._set_import_progress(progress_bar, progress_var, progress_status_var, 0.0, "Starting...", is_real=True)

        attempts: list[tuple[str, int, str]] = [
            (query_or_url, 2, "exact result with two threads"),
            (query_or_url, 1, "exact result with one thread"),
        ]
        clean_fallback = (fallback_query or "").strip()
        can_offer_fallback = bool(clean_fallback and clean_fallback != query_or_url.strip())

        def is_dialog_closing() -> bool:
            return bool(dialog_closing and dialog_closing())

        def parent_exists() -> bool:
            try:
                return bool(parent.winfo_exists())
            except (AttributeError, tk.TclError):
                return False

        def post_to_ui(callback) -> None:
            if self.shutting_down:
                return
            try:
                self.after(0, callback)
            except (RuntimeError, tk.TclError):
                pass

        def worker() -> None:
            last_returncode = 1
            last_output = ""
            try:
                for attempt_no, (attempt_query, threads, label) in enumerate(attempts, start=1):
                    command = self._build_spotdl_command(attempt_query, import_dir, threads=threads)
                    post_to_ui(lambda attempt_no=attempt_no, label=label, command=command: start_attempt(attempt_no, label, command))
                    returncode, output = self._run_spotdl_streaming(
                        command,
                        import_dir,
                        log_widget,
                        progress_var,
                        progress_bar,
                        progress_status_var,
                        cancel_event,
                        active_process,
                    )
                    if cancel_event.is_set():
                        post_to_ui(lambda output=output: finished(-2, output))
                        return
                    last_returncode = returncode
                    last_output = output
                    if returncode == 0:
                        post_to_ui(lambda output=output: finished(0, output))
                        return
                    if attempt_no < len(attempts):
                        post_to_ui(lambda: self._append_import_log(log_widget, "Exact download failed; retrying the same result with one thread..."))
                post_to_ui(lambda: finished(last_returncode, last_output))
            except Exception as err:
                post_to_ui(lambda err=err: failed(err))

        def start_attempt(attempt_no: int, label: str, command: list[str]) -> None:
            if is_dialog_closing():
                return
            self._set_import_progress(progress_bar, progress_var, progress_status_var, None, f"Attempt {attempt_no}: running")
            self._append_import_log(log_widget, f"Attempt {attempt_no}/{len(attempts)}: {label}")
            self._append_import_log(log_widget, "Running:")
            self._append_import_log(log_widget, subprocess.list2cmdline(command))

        def finished(returncode: int, output: str) -> None:
            set_busy(False)
            if active_process is not None:
                active_process["process"] = None
            self.import_active_process = None
            self._clear_status_message()

            if returncode == -2 or cancel_event.is_set():
                removed = self._cleanup_import_artifacts(import_dir, before_all_snapshot)
                self._set_import_progress(progress_bar, progress_var, progress_status_var, 0.0, "Canceled", is_real=True)
                self._set_status_message("Import canceled.", duration=2.5)
                if not is_dialog_closing():
                    suffix = f" Removed {removed} newly created partial file(s)." if removed else ""
                    self._append_import_log(log_widget, "Import canceled. No playlist changes were made." + suffix)
                return

            if returncode == 0:
                self._set_import_progress(progress_bar, progress_var, progress_status_var, 100.0, "Complete", is_real=True)
                imported_paths = self._find_new_or_modified_audio_files(import_dir, before_audio_snapshot)
                self.last_dir = import_dir
                self._add_library_folder(import_dir)
                for imported_path in imported_paths:
                    self.excluded_paths.discard(self._norm_path(imported_path))
                if imported_paths:
                    self._append_import_log(log_widget, f"Import finished. Adding {len(imported_paths)} new/updated audio file(s) to the playlist...")
                    for imported_path in imported_paths[:8]:
                        self._append_import_log(log_widget, f"Added: {imported_path.name}")
                    if len(imported_paths) > 8:
                        self._append_import_log(log_widget, f"...and {len(imported_paths) - 8} more.")
                    self.pending_import_highlight_paths = [self._norm_path(imported_path) for imported_path in imported_paths]
                    self._start_path_build(imported_paths, mode="append")
                    if parent_exists() and not is_dialog_closing():
                        messagebox.showinfo(
                            "Import complete",
                            f"Imported {len(imported_paths)} new/updated audio file(s) into:\n{import_dir}",
                            parent=parent,
                        )
                else:
                    self._append_import_log(log_widget, "Import finished, but no new audio file was detected. The song may already be downloaded.")
                    self._set_status_message("Import complete; no new audio file detected.", duration=3.0)
                    if parent_exists() and not is_dialog_closing():
                        messagebox.showinfo(
                            "Import complete",
                            "spotDL finished, but no new audio file was detected.\n\nThe song may already exist in the import folder.",
                            parent=parent,
                        )
                self._schedule_config_save()
                return

            self._cleanup_import_artifacts(import_dir, before_all_snapshot)
            if can_offer_fallback and parent_exists() and not is_dialog_closing():
                self._set_import_progress(progress_bar, progress_var, progress_status_var, 0.0, "Exact result failed", is_real=True)
                if messagebox.askyesno(
                    "Exact result failed",
                    "The exact selected result failed twice. Retry using only the song title and artist?\n\n"
                    "This fallback can choose a different upload or version.",
                    parent=parent,
                ):
                    self._append_import_log(log_widget, f"Retrying by title/artist: {clean_fallback}")
                    self._start_spotdl_import(
                        clean_fallback,
                        parent=parent,
                        log_widget=log_widget,
                        set_busy=set_busy,
                        progress_var=progress_var,
                        progress_bar=progress_bar,
                        progress_status_var=progress_status_var,
                        cancel_event=cancel_event,
                        active_process=active_process,
                        dialog_closing=dialog_closing,
                    )
                    return

            self._set_status_message("spotDL import failed.", duration=3.0)
            self._set_import_progress(progress_bar, progress_var, progress_status_var, 0.0, "Failed", is_real=True)
            if output.strip() and not is_dialog_closing():
                self._append_import_log(log_widget, self._tail_text(output, max_lines=18))
            if parent_exists() and not is_dialog_closing():
                messagebox.showerror(
                    "spotDL import failed",
                    "spotDL returned an error after two exact-result attempts. Check the log box.\n\n"
                    "Common fixes:\n"
                    "1. Run: python -m spotdl --download-ffmpeg\n"
                    "2. Run: python -m spotdl --download-deno\n"
                    "3. Run: python -m pip install --upgrade spotdl yt-dlp ytmusicapi\n"
                    "4. Try a more specific title and artist.",
                    parent=parent,
                )

        def failed(err: Exception) -> None:
            set_busy(False)
            if active_process is not None:
                active_process["process"] = None
            self.import_active_process = None
            self._clear_status_message()
            self._cleanup_import_artifacts(import_dir, before_all_snapshot)
            self._set_status_message("spotDL import failed.", duration=3.0)
            self._set_import_progress(progress_bar, progress_var, progress_status_var, 0.0, "Failed", is_real=True)
            if not is_dialog_closing():
                self._append_import_log(log_widget, f"Could not run spotDL: {err}")
            if parent_exists() and not is_dialog_closing():
                messagebox.showerror("spotDL import failed", str(err), parent=parent)

        threading.Thread(target=worker, daemon=True).start()

    def _run_spotdl_streaming(
        self,
        command: list[str],
        import_dir: Path,
        log_widget: tk.Text,
        progress_var: tk.DoubleVar,
        progress_bar: ttk.Progressbar,
        progress_status_var: tk.StringVar,
        cancel_event: threading.Event,
        active_process: dict[str, subprocess.Popen[bytes] | None] | None,
    ) -> tuple[int, str]:
        """Run spotDL and process carriage-return progress updates efficiently."""
        output_lines: list[str] = []
        if sys.platform.startswith("win"):
            creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
            creationflags |= int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            process: subprocess.Popen[bytes] = subprocess.Popen(
                command,
                cwd=str(import_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                bufsize=0,
                creationflags=creationflags,
            )
        else:
            process = subprocess.Popen(
                command,
                cwd=str(import_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                bufsize=0,
                start_new_session=True,
            )
        self.import_active_process = process
        if active_process is not None:
            active_process["process"] = process

        chunk_queue: queue.Queue[bytes | None] = queue.Queue()

        def post_to_ui(callback) -> None:
            if self.shutting_down:
                return
            try:
                self.after(0, callback)
            except (RuntimeError, tk.TclError):
                pass

        def reader() -> None:
            try:
                if process.stdout is not None:
                    while True:
                        chunk = process.stdout.read(4096)
                        if not chunk:
                            break
                        chunk_queue.put(chunk)
            finally:
                chunk_queue.put(None)

        threading.Thread(target=reader, daemon=True).start()

        last_ui_update = 0.0
        last_percent: Optional[float] = None
        seen_real_percent = False
        text_buffer = ""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def should_update_progress(percent: float) -> bool:
            nonlocal last_ui_update, last_percent
            now = time.monotonic()
            if last_percent is None or percent >= 100 or abs(percent - last_percent) >= 1.0 or now - last_ui_update >= 0.25:
                last_percent = percent
                last_ui_update = now
                return True
            return False

        def should_update_estimate() -> bool:
            nonlocal last_ui_update
            now = time.monotonic()
            if now - last_ui_update >= 0.75:
                last_ui_update = now
                return True
            return False

        def handle_console_piece(piece: str) -> None:
            nonlocal seen_real_percent
            for line in self._clean_console_output(piece):
                output_lines.append(line)
                if len(output_lines) > 2500:
                    del output_lines[:500]
                percent = self._extract_progress_percent(line)
                if percent is not None:
                    seen_real_percent = True
                    if should_update_progress(percent):
                        post_to_ui(
                            lambda percent=percent: self._set_import_progress(
                                progress_bar,
                                progress_var,
                                progress_status_var,
                                percent,
                                f"Downloading... {percent:.0f}%",
                                is_real=True,
                            ),
                        )
                    continue

                stage_progress = self._estimate_progress_from_spotdl_line(line)
                if stage_progress is not None:
                    if seen_real_percent and stage_progress < 98.0:
                        continue
                    if should_update_progress(stage_progress):
                        post_to_ui(
                            lambda stage_progress=stage_progress, line=line: self._set_import_progress(
                                progress_bar,
                                progress_var,
                                progress_status_var,
                                stage_progress,
                                self._status_from_spotdl_line(line),
                                is_real=False,
                            ),
                        )
                    continue

                if self._looks_like_download_activity(line):
                    if should_update_estimate():
                        post_to_ui(
                            lambda: self._set_import_progress(
                                progress_bar,
                                progress_var,
                                progress_status_var,
                                None,
                                "Working...",
                                is_real=False,
                            ),
                        )
                    continue
                post_to_ui(lambda line=line: self._append_import_log(log_widget, line))

        reader_done = False
        while not reader_done:
            if cancel_event.is_set() and process.poll() is None:
                self._terminate_process_tree(process)

            try:
                chunk = chunk_queue.get(timeout=0.1)
            except queue.Empty:
                if process.poll() is not None:
                    continue
                continue

            if chunk is None:
                reader_done = True
                text_buffer += decoder.decode(b"", final=True)
            else:
                text_buffer += decoder.decode(chunk)

            pieces = re.split(r"[\r\n]+", text_buffer)
            text_buffer = pieces.pop() if pieces else ""
            for piece in pieces:
                if piece.strip():
                    handle_console_piece(piece)

        if text_buffer.strip():
            handle_console_piece(text_buffer)

        returncode = process.wait()
        if active_process is not None:
            active_process["process"] = None
        self.import_active_process = None
        if cancel_event.is_set():
            return -2, "\n".join(output_lines)
        return returncode, "\n".join(output_lines)

    def _build_spotdl_command(self, query_or_url: str, import_dir: Path, threads: int = 2) -> list[str]:
        output_template = import_dir / "{artist} - {title}.{output-ext}"
        return [
            sys.executable,
            "-m",
            "spotdl",
            "--threads",
            str(max(1, threads)),
            "--output",
            str(output_template),
            "download",
            query_or_url,
        ]

    def _clean_console_output(self, text: str) -> list[str]:
        ansi_escape = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
        cleaned = ansi_escape.sub("", text).replace("\r", "\n")
        return [line.strip() for line in cleaned.splitlines() if line.strip()]

    def _extract_progress_percent(self, line: str) -> Optional[float]:
        matches = re.findall(r"(?<!\d)(100(?:\.0+)?|[1-9]?\d(?:\.\d+)?)\s*%", line)
        if not matches:
            return None
        try:
            return max(0.0, min(100.0, float(matches[-1])))
        except ValueError:
            return None

    def _estimate_progress_from_spotdl_line(self, line: str) -> Optional[float]:
        """Return an estimated import progress when spotDL does not print a real percent.

        Many spotDL/yt-dlp builds hide exact progress when stdout is captured by a
        GUI app.  These estimates keep the bar determinate instead of showing an
        indeterminate bouncing pill.  Real percentages still win whenever they are
        present in the output.
        """
        lowered = line.lower()
        current_stage_markers: tuple[tuple[tuple[str, ...], float], ...] = (
            (("processing query", "query"), 8.0),
            (("searching", "matched", "found"), 20.0),
            (("downloading", "yt-dlp"), 40.0),
            (("downloaded", "download complete"), 82.0),
            (("converting", "ffmpeg", "conversion"), 88.0),
            (("metadata", "cover", "thumbnail", "tag"), 94.0),
            (("saved", "finished", "complete"), 98.0),
        )
        for markers, estimate in current_stage_markers:
            if any(marker in lowered for marker in markers):
                return estimate
        return None

    def _status_from_spotdl_line(self, line: str) -> str:
        lowered = line.lower()
        if "processing" in lowered or "query" in lowered:
            return "Preparing..."
        if "search" in lowered or "matched" in lowered or "found" in lowered:
            return "Finding match..."
        if "download" in lowered or "yt-dlp" in lowered:
            return "Downloading..."
        if "convert" in lowered or "ffmpeg" in lowered:
            return "Converting..."
        if "metadata" in lowered or "cover" in lowered or "thumbnail" in lowered or "tag" in lowered:
            return "Tagging..."
        if "saved" in lowered or "finished" in lowered or "complete" in lowered:
            return "Finishing..."
        return "Working..."

    def _looks_like_download_activity(self, line: str) -> bool:
        lowered = line.lower()
        return any(
            phrase in lowered
            for phrase in (
                "downloading",
                "downloaded",
                "processing",
                "converting",
                "ffmpeg",
                "yt-dlp",
                "audio",
                "saving",
                "metadata",
                "thumbnail",
            )
        )

    def _set_import_progress(
        self,
        progress_bar: ttk.Progressbar,
        progress_var: tk.DoubleVar,
        progress_status_var: tk.StringVar,
        percent: Optional[float],
        status: str,
        is_real: bool = False,
    ) -> None:
        try:
            if not progress_bar.winfo_exists():
                return
        except tk.TclError:
            return

        progress_bar.stop()
        progress_bar.configure(mode="determinate")
        previous_was_estimated = bool(getattr(progress_bar, "_omp_progress_estimated", False))

        if percent is None:
            try:
                current = float(progress_var.get())
            except Exception:
                current = 0.0
            if current <= 0:
                next_value = 8.0
            elif current < 30:
                next_value = current + 4.0
            elif current < 70:
                next_value = current + 2.0
            else:
                next_value = current + 0.75
            progress_var.set(max(0.0, min(95.0, next_value)))
            setattr(progress_bar, "_omp_progress_estimated", True)
        else:
            current = float(progress_var.get())
            bounded = max(0.0, min(100.0, percent))
            if bounded < current and current < 100.0 and not (is_real and previous_was_estimated):
                bounded = current
            progress_var.set(bounded)
            setattr(progress_bar, "_omp_progress_estimated", not is_real)

        progress_status_var.set(status)

    def _snapshot_audio_files(self, folder: Path) -> dict[Path, tuple[int, int]]:
        snapshot: dict[Path, tuple[int, int]] = {}
        if not folder.exists():
            return snapshot
        for path in folder.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTS:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            snapshot[path] = (int(stat.st_mtime_ns), int(stat.st_size))
        return snapshot

    def _snapshot_folder_files(self, folder: Path) -> dict[Path, tuple[int, int]]:
        snapshot: dict[Path, tuple[int, int]] = {}
        if not folder.exists():
            return snapshot
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            snapshot[path] = (int(stat.st_mtime_ns), int(stat.st_size))
        return snapshot

    def _cleanup_import_artifacts(self, folder: Path, before: dict[Path, tuple[int, int]]) -> int:
        removed = 0
        if not folder.exists():
            return removed
        for path in folder.rglob("*"):
            if not path.is_file() or path in before:
                continue
            suffix = path.suffix.lower()
            name = path.name.lower()
            if suffix not in SUPPORTED_EXTS and suffix not in IMPORT_TEMP_EXTS and not name.endswith((".part", ".ytdl")):
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                logging.debug("Could not remove canceled import artifact: %s", path)
        return removed

    def _terminate_process_tree(self, process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        try:
            if sys.platform.startswith("win"):
                flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    check=False,
                )
            else:
                killpg = getattr(os, "killpg", None)
                getpgid = getattr(os, "getpgid", None)
                if callable(killpg) and callable(getpgid):
                    killpg(getpgid(process.pid), signal.SIGTERM)
                else:
                    process.terminate()
        except Exception:
            try:
                process.terminate()
            except Exception:
                pass

    def _find_new_or_modified_audio_files(self, folder: Path, before: dict[Path, tuple[int, int]]) -> list[Path]:
        after = self._snapshot_audio_files(folder)
        changed = [path for path, info in after.items() if before.get(path) != info]
        changed.sort(key=lambda path: path.stat().st_mtime_ns if path.exists() else 0, reverse=True)
        return changed

    def _find_possible_duplicate_tracks(self, title: str, artists: str, limit: int = 5) -> list[str]:
        normalized_title = self._normalize_song_text(title)
        primary_artist = artists.split(",")[0].strip() if artists else ""
        normalized_artist = self._normalize_song_text(primary_artist)
        if not normalized_title:
            return []

        def is_match(candidate_title: str, candidate_artist: str, filename: str) -> bool:
            candidate_title_norm = self._normalize_song_text(candidate_title)
            candidate_artist_norm = self._normalize_song_text(candidate_artist)
            filename_norm = self._normalize_song_text(Path(filename).stem)
            title_blob = candidate_title_norm or filename_norm

            title_exact = title_blob == normalized_title
            title_token_phrase = bool(re.search(rf"(?:^| ){re.escape(normalized_title)}(?: |$)", filename_norm))
            title_ratio = difflib.SequenceMatcher(None, normalized_title, title_blob).ratio()
            title_match = title_exact or title_token_phrase or title_ratio >= 0.93
            if not title_match:
                return False

            if not normalized_artist:
                return True
            artist_blob = " ".join(part for part in (candidate_artist_norm, filename_norm) if part)
            artist_phrase = bool(re.search(rf"(?:^| ){re.escape(normalized_artist)}(?: |$)", artist_blob))
            artist_ratio = difflib.SequenceMatcher(None, normalized_artist, candidate_artist_norm).ratio() if candidate_artist_norm else 0.0
            return artist_phrase or artist_ratio >= 0.9

        matches: list[str] = []
        seen: set[str] = set()
        for track in self.tracks:
            if is_match(track.title or track.path.stem, track.artist, track.filename):
                seen.add(self._track_path_key(track))
                matches.append(track.filename)
                if len(matches) >= limit:
                    return matches

        import_dir = self._ensure_import_dir()
        if import_dir.exists():
            for candidate_path in import_dir.rglob("*"):
                if not candidate_path.is_file() or candidate_path.suffix.lower() not in SUPPORTED_EXTS:
                    continue
                normalized_path = self._norm_path(candidate_path)
                if normalized_path in seen:
                    continue
                candidate = self._make_track_info(candidate_path)
                if is_match(candidate.title or candidate_path.stem, candidate.artist, candidate_path.name):
                    matches.append(candidate_path.name)
                    seen.add(normalized_path)
                    if len(matches) >= limit:
                        break
        return matches

    def _find_possible_duplicate_query(self, query: str, limit: int = 5) -> list[str]:
        if self._looks_like_music_url(query):
            return []
        normalized_query = self._normalize_song_text(query)
        if not normalized_query:
            return []
        query_tokens = set(normalized_query.split())
        matches: list[str] = []
        seen_paths: set[str] = set()

        def check_candidate(track: TrackInfo) -> bool:
            candidate = self._normalize_song_text(" ".join((track.title, track.artist, track.filename)))
            candidate_tokens = set(candidate.split())
            if not candidate_tokens:
                return False
            overlap = len(query_tokens & candidate_tokens) / max(1, len(query_tokens))
            ratio = difflib.SequenceMatcher(None, normalized_query, candidate).ratio()
            return overlap >= 0.8 or ratio >= 0.88

        for track in self.tracks:
            seen_paths.add(self._track_path_key(track))
            if check_candidate(track):
                matches.append(track.filename)
                if len(matches) >= limit:
                    return matches

        import_dir = self._ensure_import_dir()
        for candidate_path in import_dir.rglob("*"):
            normalized_path = self._norm_path(candidate_path)
            if normalized_path in seen_paths or not candidate_path.is_file() or candidate_path.suffix.lower() not in SUPPORTED_EXTS:
                continue
            track = self._make_track_info(candidate_path)
            if check_candidate(track):
                matches.append(track.filename)
                if len(matches) >= limit:
                    break
        return matches

    def _normalize_song_text(self, text: str) -> str:
        normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
        return re.sub(r"[^a-z0-9]+", " ", normalized.lower()).strip()

    def _ensure_import_dir(self) -> Path:
        IMPORT_DIR.mkdir(parents=True, exist_ok=True)
        return IMPORT_DIR

    def _open_import_folder(self) -> None:
        folder = self._ensure_import_dir()
        self._open_folder(folder)

    def _append_import_log(self, widget: tk.Text, text: str) -> None:
        try:
            if not widget.winfo_exists():
                return
            widget.configure(state="normal")
            widget.insert(tk.END, text.rstrip() + "\n")
            widget.see(tk.END)
            widget.configure(state="disabled")
        except tk.TclError:
            return

    def _tail_text(self, text: str, max_lines: int = 24) -> str:
        lines = text.splitlines()
        if len(lines) <= max_lines:
            return text.strip()
        return "\n".join(lines[-max_lines:]).strip()

    def _looks_like_music_url(self, text: str) -> bool:
        lowered = text.strip().lower()
        return lowered.startswith(("http://", "https://", "spotify:"))

    def _is_youtube_music_url(self, text: str) -> bool:
        lowered = text.strip().lower()
        return "music.youtube.com" in lowered or "youtube.com/watch" in lowered or "youtu.be/" in lowered

    # -----------------------------------------------
    # File and playlist management
    # -----------------------------------------------
    def _load_folder_replace(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.last_dir or os.getcwd(), title="Select Music Folder")
        if folder:
            self.startup_restore_allowed = False
            selected_folder = Path(folder)
            self.last_dir = selected_folder
            self.library_folders = [selected_folder]
            self._clear_exclusions_under(selected_folder)
            self._start_folder_scan(selected_folder, mode="replace")
            self._schedule_config_save()

    def _add_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.last_dir or os.getcwd(), title="Add Music Folder")
        if folder:
            self.startup_restore_allowed = False
            selected_folder = Path(folder)
            self.last_dir = selected_folder
            self._add_library_folder(selected_folder)
            self._clear_exclusions_under(selected_folder)
            self._start_folder_scan(selected_folder, mode="append")
            self._schedule_config_save()

    def _add_files(self) -> None:
        filetypes = [("Audio files", "*.mp3 *.wav *.ogg *.flac *.m4a"), ("All files", "*.*")]
        paths = filedialog.askopenfilenames(initialdir=self.last_dir or os.getcwd(), title="Add Audio Files", filetypes=filetypes)
        if not paths:
            return
        self.startup_restore_allowed = False
        selected_paths = [Path(raw_path) for raw_path in paths]
        first_parent = selected_paths[0].parent
        if first_parent.exists():
            self.last_dir = first_parent
        for selected_path in selected_paths:
            self.excluded_paths.discard(self._norm_path(selected_path))
        self._start_path_build(selected_paths, mode="append")
        self._schedule_config_save()

    def _clear_playlist(self) -> None:
        self.startup_restore_allowed = False
        if not self.tracks and not self.library_folders:
            return
        if not messagebox.askyesno("Clear Playlist", "Remove all tracks from the playlist?"):
            return
        self._begin_playlist_operation("replace")
        self.controller.replace_queue([])
        self.filtered_indices.clear()
        self.preview_index = None
        self.library_folders.clear()
        self.excluded_paths.clear()
        self.listbox.delete(0, tk.END)
        self._reset_time_display()
        self._update_now_playing_panel(None)
        self._set_status_message("Playlist cleared.", duration=2.0)
        self.title(f"Offline Music Player v{APP_VERSION}")
        self._schedule_config_save()

    def _save_playlist(self) -> None:
        if not self.tracks:
            messagebox.showinfo("Save Playlist", "There is no playlist to save yet.")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".json",
            filetypes=[("JSON files", "*.json")],
            title="Save Playlist",
        )
        if not path:
            return
        try:
            data = {"version": 2, "tracks": [str(track.path) for track in self.tracks]}
            Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")
            self._set_status_message(f"Playlist saved: {Path(path).name}", duration=2.5)
        except Exception as err:
            messagebox.showerror("Error", f"Failed to save playlist: {err}")

    def _load_playlist(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("JSON files", "*.json")], title="Load Playlist")
        if not path:
            return
        self.startup_restore_allowed = False
        try:
            raw_data = json.loads(Path(path).read_text(encoding="utf-8"))
            playlist_paths = self._parse_playlist_json(raw_data)
            if not playlist_paths:
                messagebox.showinfo("Load Playlist", "No valid file paths were found in that playlist.")
                return
            self.library_folders.clear()
            for playlist_path in playlist_paths:
                self.excluded_paths.discard(self._norm_path(playlist_path))
            self._start_path_build(playlist_paths, mode="replace")
            self._set_status_message(f"Loading playlist: {Path(path).name}", activity=True)
            self._schedule_config_save()
        except Exception as err:
            messagebox.showerror("Error", f"Failed to load playlist: {err}")

    def _parse_playlist_json(self, raw_data: object) -> list[Path]:
        if isinstance(raw_data, list):
            return [Path(item) for item in raw_data if isinstance(item, str)]
        if isinstance(raw_data, dict):
            tracks = raw_data.get("tracks", [])
            if isinstance(tracks, list):
                return [Path(item) for item in tracks if isinstance(item, str)]
        raise ValueError("Playlist JSON must be either a list of paths or a playlist object with a 'tracks' list.")

    def _restore_last_playlist_if_available(self) -> None:
        if not self.startup_restore_allowed:
            return
        self.startup_restore_allowed = False
        saved_paths_raw = self.config_data.get("last_playlist", [])
        saved_paths = [Path(raw_path) for raw_path in saved_paths_raw if isinstance(raw_path, str)] if isinstance(saved_paths_raw, list) else []

        # Migrate the old v2.2 config into explicit watched folders. This is the
        # permanent fix for songs added to a folder after the previous shutdown.
        if not self.library_folders and (self._loaded_legacy_config or "library_folders" not in self.config_data):
            if self.last_dir and self.last_dir.is_dir():
                self._add_library_folder(self.last_dir)
            if any(self._is_path_within(saved_path, IMPORT_DIR) for saved_path in saved_paths):
                self._add_library_folder(IMPORT_DIR)

        if not saved_paths and not self.library_folders:
            return

        epoch = self._begin_playlist_operation("replace")
        self._set_status_message("Refreshing previous library...", activity=True)

        def worker() -> None:
            paths_by_normalized_name: dict[str, Path] = {}

            for saved_path in saved_paths:
                normalized = self._norm_path(saved_path)
                if normalized in self.excluded_paths:
                    continue
                if saved_path.is_file() and saved_path.suffix.lower() in SUPPORTED_EXTS:
                    paths_by_normalized_name[normalized] = saved_path

            for folder in list(self.library_folders):
                if not folder.is_dir():
                    continue
                try:
                    for candidate_path in folder.rglob("*"):
                        if not candidate_path.is_file() or candidate_path.suffix.lower() not in SUPPORTED_EXTS:
                            continue
                        normalized = self._norm_path(candidate_path)
                        if normalized in self.excluded_paths:
                            continue
                        paths_by_normalized_name[normalized] = candidate_path
                except OSError as err:
                    logging.warning("Could not refresh folder %s: %s", folder, err)

            ordered_paths = sorted(paths_by_normalized_name.values(), key=lambda candidate: candidate.name.lower())
            tracks = [self._make_track_info(candidate) for candidate in ordered_paths]
            self.scan_queue.put((epoch, "replace", tracks))

        self._submit_scan_job(worker)

    def _start_folder_scan(self, folder: Path, mode: str) -> None:
        epoch = self._begin_playlist_operation(mode)
        self.title("Scanning...")
        self._set_status_message(f"Scanning {folder}...", activity=True)
        self._submit_scan_job(self._scan_folder_worker, folder, mode, epoch)

    def _scan_folder_worker(self, folder: Path, mode: str, epoch: int) -> None:
        paths: list[Path] = []
        try:
            for root, _, filenames in os.walk(folder):
                for name in filenames:
                    candidate_path = Path(root) / name
                    if candidate_path.suffix.lower() not in SUPPORTED_EXTS:
                        continue
                    normalized = self._norm_path(candidate_path)
                    if normalized in self.excluded_paths:
                        continue
                    paths.append(candidate_path)
        except OSError as err:
            logging.warning("Could not scan folder %s: %s", folder, err)
        paths.sort(key=lambda candidate: candidate.name.lower())
        tracks = [self._make_track_info(candidate) for candidate in paths]
        self.scan_queue.put((epoch, mode, tracks))

    def _start_path_build(self, paths: Iterable[Path], mode: str) -> None:
        cleaned: list[Path] = []
        seen: set[str] = set()
        for candidate_path in paths:
            normalized = self._norm_path(candidate_path)
            if normalized in seen or normalized in self.excluded_paths:
                continue
            if candidate_path.exists() and candidate_path.suffix.lower() in SUPPORTED_EXTS:
                seen.add(normalized)
                cleaned.append(candidate_path)
        if not cleaned:
            if mode == "replace":
                epoch = self._begin_playlist_operation(mode)
                self.scan_queue.put((epoch, mode, []))
            else:
                messagebox.showinfo("No audio found", "No supported audio files were found.")
            return
        epoch = self._begin_playlist_operation(mode)
        self._set_status_message("Reading track information...", activity=True)
        self._submit_scan_job(self._path_build_worker, cleaned, mode, epoch)

    def _path_build_worker(self, paths: list[Path], mode: str, epoch: int) -> None:
        tracks = [self._make_track_info(candidate_path) for candidate_path in paths]
        self.scan_queue.put((epoch, mode, tracks))

    def _make_track_info(self, path: Path) -> TrackInfo:
        duration = 0
        title = artist = album = ""
        try:
            file_stat = path.stat()
            file_size, mtime_ns = file_stat.st_size, file_stat.st_mtime_ns
        except OSError:
            file_size = mtime_ns = 0
        if MutagenFile:
            try:
                meta = MutagenFile(path)
                if meta and getattr(meta, "info", None):
                    duration = int(max(0, getattr(meta.info, "length", 0) or 0))
                title = self._read_tag_text(meta, ["title", "TITLE", "TIT2"])
                artist = self._read_tag_text(meta, ["artist", "ARTIST", "TPE1"])
                album = self._read_tag_text(meta, ["album", "ALBUM", "TALB"])
            except Exception as err:
                logging.debug("Could not read metadata for %s: %s", path, err)
        return TrackInfo(
            path=path,
            duration=duration,
            title=title,
            artist=artist,
            album=album,
            normalized_path=self._norm_path(path),
            search_blob=self._build_search_blob(path, title, artist, album),
            file_size=file_size,
            mtime_ns=mtime_ns,
        )

    def _read_tag_text(self, meta, keys: list[str]) -> str:
        if not meta or not getattr(meta, "tags", None):
            return ""
        tags = meta.tags
        for key in keys:
            try:
                value = tags.get(key) if hasattr(tags, "get") else None
            except Exception:
                value = None
            text = self._tag_value_to_text(value)
            if text:
                return text
        return ""

    def _tag_value_to_text(self, value) -> str:
        if value is None:
            return ""

        def combine(values) -> str:
            unique: list[str] = []
            for item in values:
                text = str(item).strip()
                if text and text not in unique:
                    unique.append(text)
            return "; ".join(unique)

        if isinstance(value, (list, tuple)):
            return combine(value)
        text_attr = getattr(value, "text", None)
        if isinstance(text_attr, (list, tuple)):
            return combine(text_attr)
        return str(value).strip()

    def _apply_scan_result(self, epoch: int, mode: str, new_tracks: list[TrackInfo]) -> None:
        if epoch != self.playlist_epoch:
            logging.info("Ignoring stale %s scan result from epoch %s; current epoch is %s", mode, epoch, self.playlist_epoch)
            return

        current_track = self._current_track()
        current_path = current_track.path if current_track else None
        result_message: Optional[str] = None

        if mode == "replace":
            self.controller.replace_queue(new_tracks)
            self.preview_index = None
            self._reset_time_display()
            self._update_now_playing_panel(self._current_track(), preview=bool(self.tracks))
            if not new_tracks:
                result_message = "No supported audio files were found; the playlist is now empty."
        else:
            merged_tracks = list(self.tracks)
            existing_by_path = {self._track_path_key(track): idx for idx, track in enumerate(self.tracks)}
            added = 0
            updated = 0
            for track in new_tracks:
                normalized = self._track_path_key(track)
                if normalized in self.excluded_paths:
                    continue
                existing_index = existing_by_path.get(normalized)
                if existing_index is None:
                    existing_by_path[normalized] = len(merged_tracks)
                    merged_tracks.append(track)
                    added += 1
                else:
                    merged_tracks[existing_index] = track
                    updated += 1
            self.controller.sync_queue(merged_tracks)
            if current_path is None and self.tracks:
                self.preview_index = 0
                self._update_now_playing_panel(self.tracks[0], preview=True)

            if added and updated:
                result_message = f"Added {added} and refreshed {updated} track(s)."
            elif added:
                result_message = f"Added {added} new track(s)."
            elif updated:
                result_message = f"Refreshed {updated} track(s)."
            else:
                result_message = "No new tracks were added."

        highlight_index: int | None = None
        if self.pending_import_highlight_paths:
            track_indices_by_path = {self._track_path_key(track): idx for idx, track in enumerate(self.tracks)}
            for normalized_path in self.pending_import_highlight_paths:
                highlight_index = track_indices_by_path.get(normalized_path)
                if highlight_index is not None:
                    break
            self.pending_import_highlight_paths.clear()

        self._clear_status_message()
        self._refresh_playlist()
        if highlight_index is not None:
            self._select_visible_track(highlight_index)
            self.preview_index = highlight_index
            if self.controller.snapshot().status == "stopped":
                self._update_now_playing_panel(self.tracks[highlight_index], preview=True)
        if result_message:
            self._set_status_message(result_message, duration=3.0 if mode == "replace" and not new_tracks else 2.5)
        self.title(f"Offline Music Player v{APP_VERSION}")
        self._schedule_config_save()

    def _refresh_playlist(self) -> None:
        if self.playlist_refresh_job is not None:
            try:
                self.after_cancel(self.playlist_refresh_job)
            except tk.TclError:
                pass
            self.playlist_refresh_job = None

        filter_text = self.search_var.get().strip().lower()
        favorites_only = bool(self.show_favorites_only_var.get())
        visible_indices: list[int] = []
        rows: list[str] = []

        for idx, track in enumerate(self.tracks):
            if favorites_only and not self._is_favorite_track(track):
                continue
            if filter_text and filter_text not in self._search_blob(track):
                continue
            visible_indices.append(idx)
            rows.append(self._format_track_row(idx, track))

        self.filtered_indices = visible_indices
        self.visible_positions = {track_index: visible_index for visible_index, track_index in enumerate(visible_indices)}
        self.listbox.delete(0, tk.END)
        if rows:
            self.listbox.insert(tk.END, *rows)

        self._highlight_current()
        self._update_status_bar()

    def _format_track_row(self, idx: int, track: TrackInfo) -> str:
        star = "★" if self._is_favorite_track(track) else " "
        duration = self._format_time(track.duration) if track.duration else "--:--"
        number = idx + 1
        return f"{star} {number:03d}. {track.filename}  [{duration}]"

    def _search_blob(self, track: TrackInfo) -> str:
        if not track.search_blob:
            track.search_blob = self._build_search_blob(track.path, track.title, track.artist, track.album)
        return track.search_blob

    def _highlight_current(self) -> None:
        self.listbox.selection_clear(0, tk.END)
        target_index = self.preview_index if self.preview_index is not None else self.current_index
        visible_pos = self.visible_positions.get(target_index)
        if visible_pos is None:
            self._update_favorite_button()
            return
        self.listbox.selection_set(visible_pos)
        self.listbox.see(visible_pos)
        self._update_favorite_button()

    def _select_visible_track(self, track_index: int) -> None:
        visible_pos = self.visible_positions.get(track_index)
        if visible_pos is None:
            return
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(visible_pos)
        self.listbox.activate(visible_pos)
        self.listbox.see(visible_pos)

    def _preview_selected_track(self) -> None:
        idx = self._selected_track_index()
        if idx is None:
            self.preview_index = None
            self._update_favorite_button()
            return
        if idx == self.current_index and self.controller.snapshot().status != "stopped":
            self.preview_index = None
            self._update_now_playing_panel(self.tracks[idx], preview=False)
        else:
            self.preview_index = idx
            self._update_now_playing_panel(self.tracks[idx], preview=True)

    def _sort_playlist(self, key: str) -> None:
        if not self.tracks:
            return
        current_track = self._current_track()
        current_path = current_track.path if current_track else None
        preview_track = self.tracks[self.preview_index] if self.preview_index is not None and 0 <= self.preview_index < len(self.tracks) else None
        preview_path = preview_track.path if preview_track else None

        key_functions = {
            "filename": lambda track: track.filename.lower(),
            "artist": lambda track: (track.artist.lower(), track.filename.lower()),
            "title": lambda track: (track.display_title.lower(), track.filename.lower()),
            "album": lambda track: (track.album.lower(), track.artist.lower(), track.filename.lower()),
            "duration": lambda track: (track.duration, track.filename.lower()),
        }
        sorted_tracks = sorted(self.tracks, key=key_functions.get(key, key_functions["filename"]))
        self.controller.sync_queue(sorted_tracks)
        if preview_path:
            preview_index = self._index_for_path(preview_path)
            self.preview_index = preview_index if preview_index >= 0 else None
        self._refresh_playlist()
        self._set_status_message(f"Sorted by {key}.", duration=2.0)
        self._schedule_config_save()

    def _remove_selected(self) -> None:
        idx = self._selected_track_index()
        if idx is None:
            return
        removed_track = self.tracks[idx]
        self.excluded_paths.add(self._norm_path(removed_track.path))
        remaining = list(self.tracks)
        remaining.pop(idx)
        self.controller.sync_queue(remaining)
        if self.preview_index is not None:
            if idx == self.preview_index:
                self.preview_index = None
            elif idx < self.preview_index:
                self.preview_index -= 1
        if self.controller.snapshot().status == "stopped":
            self.preview_index = self.current_index if self.current_index >= 0 else None
            self._update_now_playing_panel(self._current_track(), preview=bool(self.tracks))

        if not self.tracks:
            self.preview_index = None
            self.title(f"Offline Music Player v{APP_VERSION}")
            self._update_now_playing_panel(None)

        self._refresh_playlist()
        self._set_status_message(f"Removed from library: {removed_track.filename}", duration=2.5)
        self._schedule_config_save()

    def _move_up(self) -> None:
        sel = self.listbox.curselection()
        if not sel or sel[0] == 0:
            return
        visible_index = sel[0]
        index_a, index_b = self.filtered_indices[visible_index], self.filtered_indices[visible_index - 1]
        self._swap_tracks(index_a, index_b)
        self._refresh_playlist()
        self.listbox.selection_set(visible_index - 1)
        self._schedule_config_save()

    def _move_down(self) -> None:
        sel = self.listbox.curselection()
        if not sel or sel[0] >= len(self.filtered_indices) - 1:
            return
        visible_index = sel[0]
        index_a, index_b = self.filtered_indices[visible_index], self.filtered_indices[visible_index + 1]
        self._swap_tracks(index_a, index_b)
        self._refresh_playlist()
        self.listbox.selection_set(visible_index + 1)
        self._schedule_config_save()

    def _swap_tracks(self, index_a: int, index_b: int) -> None:
        updated = list(self.tracks)
        updated[index_a], updated[index_b] = updated[index_b], updated[index_a]
        self.controller.sync_queue(updated)
        if self.preview_index == index_a:
            self.preview_index = index_b
        elif self.preview_index == index_b:
            self.preview_index = index_a

    def _play_selected(self) -> None:
        idx = self._selected_track_index()
        if idx is not None:
            self.controller.play(idx)

    def _toggle_playback(self) -> None:
        if self.controller.snapshot().status == "stopped" and self.preview_index is not None:
            self.controller.play(self.preview_index)
        else:
            self.controller.toggle_pause()

    def _stop_playback(self) -> None:
        self.controller.stop()

    def _next_track(self) -> None:
        self.controller.next()

    def _prev_track(self) -> None:
        self.controller.previous()

    def _toggle_shuffle(self) -> None:
        self.controller.set_shuffle(not self.shuffle_enabled)

    def _cycle_repeat(self) -> None:
        self.controller.set_repeat(RepeatMode.next_mode(self.repeat_mode))

    # -----------------------------------------------
    # Seeking, volume, and progress
    # -----------------------------------------------
    def _begin_seek(self, _event: tk.Event) -> None:
        self.is_seeking = True

    def _preview_seek(self, value: str) -> None:
        if not self.is_seeking:
            return
        secs = float(value)
        total = self.controller.snapshot().duration_s
        self.elapsed_label.config(text=self._format_time(secs))
        self.remaining_label.config(text=f"-{self._format_time(max(total - secs, 0))}" if total else "-??:??")

    def _seek_track(self, _event: tk.Event) -> None:
        self.is_seeking = False
        target = float(self.progress.get())
        if not self.controller.seek(target):
            # Failure presentation comes only from subscribe_failures.
            self._on_playback_position(PositionUpdate(
                self.controller.snapshot().track_generation,
                self.controller.snapshot().position_s,
                self.controller.snapshot().duration_s,
            ))

    def _set_volume_from_slider(self, value: str) -> None:
        if getattr(self, "_syncing_volume", False):
            return
        try:
            volume = max(0.0, min(1.0, float(value)))
        except ValueError:
            volume = 0.7
        self.controller.set_volume(volume)
        if hasattr(self, "config_save_job"):
            self._schedule_config_save(delay_ms=1000)

    def _adjust_volume(self, delta: float) -> None:
        self.controller.adjust_volume(delta)

    def _toggle_mute(self) -> None:
        self.controller.toggle_mute()

    def _set_progress_range(self, duration: int) -> None:
        self.progress.configure(to=max(duration, 1))

    def _reset_time_display(self) -> None:
        self.progress.configure(to=100)
        self.progress.set(0)
        self.elapsed_label.config(text="00:00")
        self.remaining_label.config(text="-00:00")

    def _on_playback_state(self, state: PlaybackSnapshot) -> None:
        if self.shutting_down:
            return
        changed_track = state.track_generation != self._last_playback_generation
        changed_queue = state.queue_revision != self._last_queue_revision
        if changed_track or changed_queue:
            self._last_playback_generation = state.track_generation
            self._last_queue_revision = state.queue_revision
            if state.track is not None:
                self.preview_index = None
                self._update_now_playing_panel(self._current_track())
                if changed_track:
                    self._add_recent_track(state.track.path)
            elif changed_track or self.preview_index is None:
                self.preview_index = state.current_index if state.current_index >= 0 else None
                self._update_now_playing_panel(self._current_track(), preview=bool(self._current_track()))
            self._highlight_current()
        self._update_panel_heading(preview=state.status == "stopped" or (self.preview_index is not None and self.preview_index != state.current_index))
        self.shuffle_button.config(text=f"Shuffle: {'On' if state.shuffle_enabled else 'Off'}")
        self.repeat_button.config(text=RepeatMode.label(state.repeat_mode))
        self._syncing_volume = True
        try:
            self.volume_var.set(state.volume)
        finally:
            self._syncing_volume = False
        self.volume_label.config(text=f"{round(state.volume * 100)}%")
        self.mute_button.config(text="Unmute" if state.is_muted else "Restore Volume" if state.volume <= 0 else "Mute")
        if state.track:
            self.title(f"{'▶' if state.status == 'playing' else '⏸'} {state.track.filename}")
        else:
            self.title(f"Offline Music Player v{APP_VERSION}")
        self._update_status_bar()
        self._schedule_config_save()

    def _on_playback_position(self, update: PositionUpdate) -> None:
        if self.shutting_down or self.is_seeking:
            return
        if update.track_generation != self.controller.snapshot().track_generation:
            return
        self._set_progress_range(int(update.duration_s)) if update.duration_s else self.progress.configure(to=100)
        self.progress.set(update.position_s)
        self.elapsed_label.config(text=self._format_time(update.position_s))
        self.remaining_label.config(
            text=f"-{self._format_time(max(update.duration_s - update.position_s, 0))}" if update.duration_s else "-??:??"
        )

    def _on_playback_failure(self, failure: CommandFailure) -> None:
        if not self.shutting_down:
            messagebox.showerror("Playback Error", failure.message, parent=self)
    # -----------------------------------------------
    # Metadata and album art
    # -----------------------------------------------
    def _update_now_playing_panel(self, track: Optional[TrackInfo], preview: bool = False) -> None:
        self._update_panel_heading(preview=preview)
        if not track:
            self.now_title_var.set("No track selected")
            self.now_artist_var.set("—")
            self.now_album_var.set("—")
            self.now_duration_var.set("—")
            self.now_path_var.set("—")
            self.album_art_request_id += 1
            self.artwork.cancel(self._main_art_request)
            self._main_art_request = None
            self.art_label.config(image="", text="No album art")
            self.album_art = None
            self._update_favorite_button()
            return
        self.now_title_var.set(track.title or track.path.stem)
        self.now_artist_var.set(track.artist or "Unknown artist")
        self.now_album_var.set(track.album or "Unknown album")
        self.now_duration_var.set(self._format_long_time(track.duration) if track.duration else "Unknown")
        self.now_path_var.set(track.filename)
        self._display_album_art(track)
        self._update_favorite_button()

    def _update_panel_heading(self, preview: bool = False) -> None:
        if preview or self.controller.snapshot().status == "stopped":
            self.now_heading_var.set("Selected Track:")
        elif self.is_paused:
            self.now_heading_var.set("Paused:")
        else:
            self.now_heading_var.set("Now Playing:")

    def _display_album_art(self, track: TrackInfo) -> None:
        self.album_art_request_id += 1
        request_id = self.album_art_request_id
        self.artwork.cancel(self._main_art_request)
        self._main_art_request = None
        self.art_label.config(image="", text="Loading album art...")
        self.album_art = None
        self._main_art_request = self.artwork.request(
            track.path, track.file_size, track.mtime_ns, ALBUM_ART_SIZE,
            lambda rendered: self._apply_album_art_result(request_id, rendered),
        )

    def _apply_album_art_result(self, request_id: int, rendered: Optional[bytes]) -> None:
        if self.shutting_down or request_id != self.album_art_request_id:
            return
        self._main_art_request = None
        if not rendered:
            self.art_label.config(image="", text="No album art")
            self.album_art = None
            return
        try:
            self.album_art = tk.PhotoImage(data=base64.b64encode(rendered).decode("ascii"))
            self.art_label.config(image=self.album_art, text="")
        except tk.TclError as err:
            logging.debug("Could not display prepared album art: %s", err)
            self.art_label.config(image="", text="No album art")
            self.album_art = None
    # -----------------------------------------------
    # Favorites, recent tracks, and context actions
    # -----------------------------------------------
    def _toggle_favorite_current_or_selected(self) -> None:
        idx = self._selected_track_index()
        if idx is None:
            idx = self.current_index if 0 <= self.current_index < len(self.tracks) else None
        if idx is None:
            return
        self._toggle_favorite_index(idx)

    def _toggle_favorite_selected(self) -> None:
        idx = self._selected_track_index()
        if idx is not None:
            self._toggle_favorite_index(idx)

    def _toggle_favorite_index(self, idx: int) -> None:
        track = self.tracks[idx]
        normalized = self._track_path_key(track)
        if normalized in self.favorite_paths:
            self.favorite_paths.remove(normalized)
            message = f"Removed favorite: {track.filename}"
        else:
            self.favorite_paths.add(normalized)
            message = f"Favorited: {track.filename}"
        self._refresh_playlist()
        self._update_favorite_button()
        self._set_status_message(message, duration=2.5)
        self._schedule_config_save()

    def _is_favorite(self, path: Path) -> bool:
        return self._norm_path(path) in self.favorite_paths

    def _is_favorite_track(self, track: TrackInfo) -> bool:
        return self._track_path_key(track) in self.favorite_paths

    def _update_favorite_button(self) -> None:
        if not hasattr(self, "favorite_button"):
            return
        idx = self._favorite_target_index()
        track = self.tracks[idx] if idx is not None else None
        text = "★ Favorite" if track and self._is_favorite_track(track) else "☆ Favorite"
        self.favorite_button.config(text=text)

    def _favorite_target_index(self) -> Optional[int]:
        selected = self._selected_track_index() if hasattr(self, "listbox") else None
        if selected is not None:
            return selected
        if self.preview_index is not None and 0 <= self.preview_index < len(self.tracks):
            return self.preview_index
        if 0 <= self.current_index < len(self.tracks):
            return self.current_index
        return None

    def _add_recent_track(self, path: Path) -> None:
        normalized = self._norm_path(path)
        self.recent_paths = [p for p in self.recent_paths if p != normalized]
        self.recent_paths.insert(0, normalized)
        self.recent_paths = self.recent_paths[:MAX_RECENT_TRACKS]

    def _rebuild_recent_menu(self) -> None:
        self.recent_menu.delete(0, tk.END)
        valid_recent = [Path(p) for p in self.recent_paths if Path(p).exists()]
        if not valid_recent:
            self.recent_menu.add_command(label="No recent tracks", state="disabled")
            return
        for path in valid_recent[:MAX_RECENT_TRACKS]:
            self.recent_menu.add_command(label=path.name, command=lambda p=path: self._play_recent_track(p))
        self.recent_menu.add_separator()
        self.recent_menu.add_command(label="Clear Recent", command=self._clear_recent_tracks)

    def _play_recent_track(self, path: Path) -> None:
        self.excluded_paths.discard(self._norm_path(path))
        idx = self._index_for_path(path)
        if idx == -1:
            track = self._make_track_info(path)
            self.controller.sync_queue([*self.tracks, track])
            idx = len(self.tracks) - 1
            self._refresh_playlist()
        self.preview_index = None
        self.controller.play(idx)
        self._schedule_config_save()

    def _clear_recent_tracks(self) -> None:
        self.recent_paths.clear()
        self._set_status_message("Recent tracks cleared.", duration=2.0)
        self._schedule_config_save()

    def _show_context_menu(self, event: tk.Event) -> None:
        if self.listbox.size() == 0:
            return
        idx = self.listbox.nearest(event.y)
        if idx < 0 or idx >= self.listbox.size():
            return
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(idx)
        self.ctx_menu.tk_popup(event.x_root, event.y_root)
        self.ctx_menu.grab_release()

    def _open_selected_location(self) -> None:
        idx = self._selected_track_index()
        if idx is not None:
            self._open_folder(self.tracks[idx].path.parent)

    def _open_current_location(self) -> None:
        idx = self.preview_index if self.preview_index is not None else self.current_index
        if 0 <= idx < len(self.tracks):
            self._open_folder(self.tracks[idx].path.parent)

    def _open_folder(self, folder: Path) -> None:
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as err:
            messagebox.showerror("Open Folder", f"Could not open folder:\n{folder}\n\n{err}")

    def _copy_selected_path(self) -> None:
        idx = self._selected_track_index()
        if idx is None:
            return
        selected_path = str(self.tracks[idx].path)
        self.clipboard_clear()
        self.clipboard_append(selected_path)
        self._set_status_message("Copied file path to clipboard.", duration=2.0)

    def _poll_pygame(self) -> None:
        while True:
            try:
                epoch, mode, tracks = self.scan_queue.get_nowait()
            except queue.Empty:
                break
            self._apply_scan_result(epoch, mode, tracks)

        self.artwork.drain()
        self.waveforms.drain()
        self.lyrics.drain()

        self.controller.poll()
        if not self.shutting_down:
            self.poll_job = self.after(self.POLL_INTERVAL_MS, self._poll_pygame)

    def _update_status_bar(self) -> None:
        if not hasattr(self, "status_var"):
            return
        if self.status_is_activity:
            return
        if time.monotonic() < self.status_message_until:
            return

        total_tracks = len(self.tracks)
        shown_tracks = len(self.filtered_indices) if hasattr(self, "filtered_indices") else total_tracks
        total_duration = sum(track.duration for track in self.tracks)
        volume = round(float(self.volume_var.get()) * 100) if hasattr(self, "volume_var") else 70
        state = self.controller.snapshot().status.capitalize()
        details = (
            f"{shown_tracks}/{total_tracks} tracks | "
            f"Total {self._format_long_time(total_duration)} | "
            f"Volume {volume}% | "
            f"Shuffle {'On' if self.shuffle_enabled else 'Off'} | "
            f"{RepeatMode.label(self.repeat_mode)} | "
            f"{state}"
        )
        self.status_var.set(details)

    def _set_status_message(self, text: str, duration: float = 0.0, activity: bool = False) -> None:
        if not hasattr(self, "status_var"):
            return
        if self.status_message_job is not None:
            try:
                self.after_cancel(self.status_message_job)
            except tk.TclError:
                pass
            self.status_message_job = None
        self.status_is_activity = activity
        self.status_message_until = float("inf") if activity else time.monotonic() + max(0.0, duration)
        self.status_var.set(text)
        if not activity and duration > 0:
            self.status_message_job = self.after(max(1, int(duration * 1000)), self._expire_status_message)

    def _expire_status_message(self) -> None:
        self.status_message_job = None
        self.status_message_until = 0.0
        self.status_is_activity = False
        self._update_status_bar()

    def _clear_status_message(self) -> None:
        if self.status_message_job is not None:
            try:
                self.after_cancel(self.status_message_job)
            except tk.TclError:
                pass
            self.status_message_job = None
        self.status_message_until = 0.0
        self.status_is_activity = False

    def _format_time(self, seconds: float) -> str:
        total_seconds = max(0, int(seconds))
        minutes, secs = divmod(total_seconds, 60)
        return f"{minutes:02}:{secs:02}"

    def _format_long_time(self, seconds: float) -> str:
        total_seconds = max(0, int(seconds))
        hours, remainder = divmod(total_seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours:d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    # -----------------------------------------------
    # Helpers
    # -----------------------------------------------
    def _selected_track_index(self) -> Optional[int]:
        sel = self.listbox.curselection()
        if not sel:
            return None
        visible_index = sel[0]
        if not (0 <= visible_index < len(self.filtered_indices)):
            return None
        return self.filtered_indices[visible_index]

    def _current_track(self) -> Optional[TrackInfo]:
        if 0 <= self.current_index < len(self.tracks):
            return self.tracks[self.current_index]
        return None

    def _index_for_path(self, path: Path) -> int:
        normalized = self._norm_path(path)
        for idx, track in enumerate(self.tracks):
            if self._track_path_key(track) == normalized:
                return idx
        return -1

    def _norm_path(self, path: Path) -> str:
        try:
            return str(path.resolve()).lower() if sys.platform.startswith("win") else str(path.resolve())
        except Exception:
            return str(path).lower() if sys.platform.startswith("win") else str(path)

    def _track_path_key(self, track: TrackInfo) -> str:
        if not track.normalized_path:
            track.normalized_path = self._norm_path(track.path)
        return track.normalized_path

    def _build_search_blob(self, path: Path, title: str, artist: str, album: str) -> str:
        return " ".join((path.name, title, artist, album, str(path))).lower()

    def _same_path(self, left: Path, right: Path) -> bool:
        return self._norm_path(left) == self._norm_path(right)

    def _is_path_within(self, path: Path, folder: Path) -> bool:
        try:
            path.resolve().relative_to(folder.resolve())
            return True
        except (OSError, ValueError):
            return False

    def _add_library_folder(self, folder: Path) -> None:
        if not folder.is_dir():
            return
        if not any(self._same_path(folder, current) for current in self.library_folders):
            self.library_folders.append(folder)

    def _clear_exclusions_under(self, folder: Path) -> None:
        self.excluded_paths = {
            normalized
            for normalized in self.excluded_paths
            if not self._is_path_within(Path(normalized), folder)
        }

    def _submit_scan_job(self, callback, *args: Any) -> None:
        self.scan_job_queue.put((callback, args))

    def _scan_job_loop(self) -> None:
        while True:
            job = self.scan_job_queue.get()
            if job is None:
                return
            callback, args = job
            try:
                callback(*args)
            except Exception as err:
                logging.exception("Background library job failed: %s", err)

    def _begin_playlist_operation(self, mode: str) -> int:
        if mode == "replace":
            self.playlist_epoch += 1
        return self.playlist_epoch

    def _favorites_filter_changed(self) -> None:
        self._refresh_playlist()
        self._schedule_config_save()

    def _schedule_playlist_refresh(self, *_trace_args: str) -> None:
        if self.shutting_down:
            return
        if self.playlist_refresh_job is not None:
            try:
                self.after_cancel(self.playlist_refresh_job)
            except tk.TclError:
                pass
        self.playlist_refresh_job = self.after(self.SEARCH_REFRESH_DELAY_MS, self._refresh_playlist)

    def _focus_search(self) -> None:
        self.filter_entry.focus_set()
        self.filter_entry.select_range(0, tk.END)

    def _clear_search(self) -> None:
        if self.search_var.get():
            self.search_var.set("")
            self._refresh_playlist()

    def _show_shortcuts(self) -> None:
        messagebox.showinfo(
            "Keyboard Shortcuts",
            "Space: Play/Pause\n"
            "Left / Right: Previous / Next\n"
            "Up / Down: Volume\n"
            "S: Shuffle\n"
            "R: Repeat\n"
            "F: Favorite\n"
            "M: Mute\n"
            "Ctrl+F: Search\n"
            "Esc: Clear search\n"
            "Ctrl+O: Load folder\n"
            "Ctrl+Shift+O: Add folder\n"
            "Ctrl+Shift+A: Add files\n"
            "Ctrl+I: Import from Spotify/YouTube Music\n"
            "Ctrl+S: Save playlist",
        )

    def _show_about(self) -> None:
        messagebox.showinfo(
            "About",
            f"Offline Music Player v{APP_VERSION}\n\n"
            "Supports MP3, WAV, OGG, and FLAC.\n"
            "Optional extras: mutagen for metadata and Pillow for album art.",
        )

    def _on_close(self) -> None:
        if self.shutting_down:
            return
        self.shutting_down = True
        for job_name in ("poll_job", "restore_job", "status_message_job", "config_save_job", "playlist_refresh_job"):
            job = getattr(self, job_name, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, job_name, None)
        if self.import_active_process is not None and self.import_active_process.poll() is None:
            self._terminate_process_tree(self.import_active_process)
        for widget_id, record in self.widget_manager.export_config()["instances"].items():
            if isinstance(record, dict) and record.get("type") in ("desktop_artwork", "desktop_controls", "desktop_metadata"):
                widget = self.widget_manager.get_widget(widget_id)
                if widget is not None:
                    widget._persist_geometry()
        self._save_config()
        self.scan_job_queue.put(None)
        logging.info("Shutting down player.")
        self.widget_manager.close()
        self.overlay = None
        self.desktop_lyrics = None
        self.desktop_artwork = None
        self.desktop_controls = None
        self.desktop_metadata = None
        self.artwork.cancel(self._main_art_request)
        self.artwork.close()
        self.waveforms.close()
        self.lyrics.close()
        self._state_unsubscribe()
        self._position_unsubscribe()
        self._failure_unsubscribe()
        self.controller.close()
        self.destroy()

if __name__ == "__main__":
    app = MusicPlayer()
    app.mainloop()
