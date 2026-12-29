"""Compact Now Playing view; playback and artwork remain shared services."""

from __future__ import annotations

import base64
import hashlib
import math
import tkinter as tk
from collections.abc import Callable, Mapping

from overlay_placement import (
    DEFAULT_SCALE,
    MonitorWorkArea,
    Rect,
    clamp_rect,
    clamp_scale,
    monitor_for_rect,
    monitor_work_areas,
    restore_rect,
    save_layout,
)
from overlay_resources import ArtworkService
from lyrics_service import LyricsResult, LyricsService, LyricLine, active_line_index
from playback_controller import PlaybackController, PlaybackSnapshot, PositionUpdate
from waveform_service import WaveformService


class DesktopOverlay(tk.Toplevel):
    WIDTH = 332
    HEIGHT = 96
    ART_SIZE = 72
    MONITOR_POLL_MS = 2000

    def __init__(
        self,
        root: tk.Tk,
        controller: PlaybackController,
        artwork: ArtworkService,
        waveforms: WaveformService,
        lyrics: LyricsService,
        on_hide: Callable[[], None],
        *,
        initial_layout: Mapping[str, object] | None = None,
        on_layout_changed: Callable[[dict[str, object]], None] | None = None,
        initial_lyric_offsets: Mapping[str, float] | None = None,
        on_lyric_offsets_changed: Callable[[dict[str, float]], None] | None = None,
        monitor_provider: Callable[[], list[MonitorWorkArea]] = monitor_work_areas,
    ) -> None:
        super().__init__(root)
        self.withdraw()
        self.overrideredirect(True)
        self.configure(bg="#2e2e2e")
        self.protocol("WM_DELETE_WINDOW", on_hide)
        self._controller = controller
        self._artwork = artwork
        self._waveforms = waveforms
        self._lyrics = lyrics
        self._on_layout_changed = on_layout_changed
        self._lyric_offsets = dict(initial_lyric_offsets or {})
        self._on_lyric_offsets_changed = on_lyric_offsets_changed
        self._monitor_provider = monitor_provider
        self._layout = dict(initial_layout or {})
        self._scale = clamp_scale(self._layout.get("scale", DEFAULT_SCALE))
        self._topmost = bool(self._layout.get("topmost", True))
        self._locked = bool(self._layout.get("locked", False))
        self._opacity = self._normalized_opacity(self._layout.get("opacity", 1.0))
        self._waveform_enabled = bool(self._layout.get("waveform_visible", False))
        self._lyrics_enabled = bool(self._layout.get("lyrics_visible", False))
        self._collapsed = bool(self._layout.get("collapsed", False))
        self._header_order = self._validated_order(self._layout.get("header_order"), ("art", "metadata"))
        self._lower_order = self._validated_order(self._layout.get("lower_order"), ("waveform", "lyrics"))
        self._edit_layout = False
        self._drag_module: str | None = None
        self._lyrics_request: int | None = None
        self._lyrics_identity: tuple[object, ...] | None = None
        self._lyrics_serial = 0
        self._lyric_lines: tuple[LyricLine, ...] = ()
        self._lyric_index = -2
        self._lyric_targets: dict[int, LyricLine] = {}
        self._lyric_offset = 0.0
        self._last_position = 0.0
        self._waveform_request: int | None = None
        self._waveform_identity: tuple[object, ...] | None = None
        self._waveform_peaks: tuple[float, ...] | None = None
        self.waveform_bars: list[int] = []
        self._filled_bars = 0
        self._playhead_item: int | None = None
        self._fallback_progress_item: int | None = None
        self._hover_item: int | None = None
        self._waveform_width = 1
        self._seek_preview: float | None = None
        self._seek_generation: int | None = None
        self._resource_generation = -1
        self._placement_initialized = False
        self._monitor_check_job: str | None = None
        self._transition_job: str | None = None
        self._last_transition_generation = -1
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._art_request: int | None = None
        self._art_identity: tuple[object, ...] | None = None
        self._photo: tk.PhotoImage | None = None
        self._closed = False

        self.container = tk.Frame(self, bg="#2e2e2e", highlightbackground="#555555", highlightthickness=1)
        self.container.pack(fill="both", expand=True)
        self.art_label = tk.Label(self.container, bg="#202020", fg="#cfcfcf", text="No art", font=("Segoe UI", 8))
        self.title_var = tk.StringVar(value="Nothing playing")
        self.artist_var = tk.StringVar(value="")
        self.title_label = tk.Label(self.container, textvariable=self.title_var, bg="#2e2e2e", fg="#ffffff", anchor="w")
        self.artist_label = tk.Label(self.container, textvariable=self.artist_var, bg="#2e2e2e", fg="#cfcfcf", anchor="w")
        self.waveform_canvas = tk.Canvas(self.container, bg="#202020", highlightthickness=0)
        self.time_var = tk.StringVar(value="0:00 / --:--")
        self.lyrics_text = tk.Text(self.container, bg="#202020", fg="#cfcfcf", relief="flat",
                                   wrap="word", state="disabled", cursor="arrow", takefocus=False,
                                   highlightthickness=0, padx=7, pady=4)
        self.lyrics_text.tag_configure("current_lyric", foreground="#65c8ff", justify="center", font=("Segoe UI", 10, "bold"))
        self.lyrics_text.tag_configure("secondary_lyric", foreground="#999999", justify="center")
        self.lyrics_text.tag_configure("lyrics_action", foreground="#65c8ff", underline=True)
        self.controls = tk.Frame(self.container, bg="#2e2e2e")
        button_style = {"width": 2, "takefocus": True, "padx": 1, "pady": 0, "borderwidth": 0,
                        "bg": "#2e2e2e", "fg": "#d9d9d9", "activebackground": "#3a3a3a", "activeforeground": "#65c8ff",
                        "relief": "flat", "highlightthickness": 0}
        self.previous_button = tk.Button(self.controls, text="⏮", command=controller.previous, **button_style)
        self.play_pause_button = tk.Button(self.controls, text="▶", command=controller.toggle_pause, **button_style)
        self.next_button = tk.Button(self.controls, text="⏭", command=controller.next, **button_style)
        for button in (self.previous_button, self.play_pause_button, self.next_button):
            button.pack(side="left", padx=2)
        self.chevron_button = tk.Button(self.container, text="⌄" if self._collapsed else "⌃",
                                        command=self.toggle_collapse, **button_style)
        self.volume_frame = tk.Frame(self.container, bg="#2e2e2e")
        self.volume_button = tk.Button(self.volume_frame, text="🔊", command=controller.toggle_mute, **button_style)
        self.volume_button.pack(side="left")
        self.volume_var = tk.DoubleVar(value=controller.snapshot().volume)
        self._syncing_volume = False
        self.volume_scale = tk.Scale(self.volume_frame, from_=0, to=1, resolution=.01, orient="horizontal",
                                     variable=self.volume_var, command=self._set_volume_from_slider,
                                     showvalue=False, bg="#2e2e2e", fg="#bcbcbc", troughcolor="#505050",
                                     activebackground="#65c8ff", highlightthickness=0, borderwidth=0,
                                     sliderlength=12, width=7)
        self.volume_scale.pack(side="left", fill="x", expand=True, padx=3)
        self.volume_percent = tk.Label(self.volume_frame, bg="#2e2e2e", fg="#bcbcbc", width=4, anchor="e")
        self.volume_percent.pack(side="left")
        self._topmost_var = tk.BooleanVar(value=self._topmost)
        self._locked_var = tk.BooleanVar(value=self._locked)
        self._layout_menu = tk.Menu(self, tearoff=0, bg="#2e2e2e", fg="#ffffff", activebackground="#555555", activeforeground="#ffffff")
        self._layout_menu.add_checkbutton(label="Always on Top", variable=self._topmost_var, command=lambda: self.set_topmost(self._topmost_var.get()))
        self._layout_menu.add_checkbutton(label="Lock Position", variable=self._locked_var, command=lambda: self.set_locked(self._locked_var.get()))
        self._edit_layout_var = tk.BooleanVar(value=False)
        self._layout_menu.add_checkbutton(label="Edit Layout", variable=self._edit_layout_var,
                                          command=lambda: self.set_edit_layout(self._edit_layout_var.get()))
        self._layout_menu.add_command(label="Reset Layout", command=self.reset_layout)
        scale_menu = tk.Menu(self._layout_menu, tearoff=0, bg="#2e2e2e", fg="#ffffff", activebackground="#555555", activeforeground="#ffffff")
        for label, scale in (("Small", 0.75), ("Normal", 1.0), ("Large", 1.25), ("Extra Large", 1.5)):
            scale_menu.add_command(label=label, command=lambda value=scale: self.set_scale(value))
        self._layout_menu.add_cascade(label="Scale", menu=scale_menu)
        self._waveform_var = tk.BooleanVar(value=self._waveform_enabled)
        self._layout_menu.add_checkbutton(label="Show Waveform", variable=self._waveform_var,
                                          command=lambda: self.set_waveform_visible(self._waveform_var.get()))
        self._lyrics_var = tk.BooleanVar(value=self._lyrics_enabled)
        self._layout_menu.add_checkbutton(label="Show Lyrics", variable=self._lyrics_var,
                                          command=lambda: self.set_lyrics_visible(self._lyrics_var.get()))
        self._layout_menu.add_command(label="Search Again for Lyrics", command=self.search_again_lyrics)
        self._layout_menu.add_command(label="Choose Lyrics Match…", command=self.choose_lyrics_match)
        offset_menu = tk.Menu(self._layout_menu, tearoff=0, bg="#2e2e2e", fg="#ffffff")
        offset_menu.add_command(label="Earlier  −0.5 s", command=lambda: self.adjust_lyrics_offset(-0.5))
        offset_menu.add_command(label="Later  +0.5 s", command=lambda: self.adjust_lyrics_offset(0.5))
        offset_menu.add_command(label="Reset  0.0 s", command=self.reset_lyrics_offset)
        self._layout_menu.add_cascade(label="Lyrics Offset", menu=offset_menu)
        mode_menu = tk.Menu(self._layout_menu, tearoff=0, bg="#2e2e2e", fg="#ffffff")
        self._mode_menu = mode_menu
        mode_menu.add_command(label=f"Current: {self.presentation_mode}", state="disabled")
        mode_menu.add_separator()
        for mode in ("Compact", "Standard", "Full"):
            mode_menu.add_command(label=mode, command=lambda selected=mode: self.set_presentation_mode(selected))
        self._layout_menu.add_cascade(label="Presentation", menu=mode_menu)
        opacity_menu = tk.Menu(self._layout_menu, tearoff=0, bg="#2e2e2e", fg="#ffffff", activebackground="#555555", activeforeground="#ffffff")
        for label, opacity in (("60%", 0.6), ("80%", 0.8), ("100%", 1.0)):
            opacity_menu.add_command(label=label, command=lambda value=opacity: self.set_opacity(value))
        self._layout_menu.add_cascade(label="Opacity", menu=opacity_menu)
        self._layout_menu.add_separator()
        self._layout_menu.add_command(label="Open Main Player", command=self.open_main_player)

        for widget in (self.container, self.art_label, self.title_label, self.artist_label, self.lyrics_text):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._finish_drag)
            widget.bind("<Button-3>", self._show_layout_menu)
        self.waveform_canvas.bind("<ButtonPress-1>", self._waveform_press)
        self.waveform_canvas.bind("<B1-Motion>", self._waveform_motion)
        self.waveform_canvas.bind("<ButtonRelease-1>", self._waveform_release)
        self.waveform_canvas.bind("<Motion>", self._waveform_hover)
        self.waveform_canvas.bind("<Leave>", self._waveform_leave)
        self.waveform_canvas.bind("<Button-3>", self._show_layout_menu)
        self.lyrics_text.bind("<Button-1>", self._lyric_click)
        for widget in (self.volume_frame, self.volume_button, self.volume_scale, self.volume_percent):
            widget.bind("<MouseWheel>", self._volume_wheel)
        self._transport_pressed = False
        for button in (self.previous_button, self.play_pause_button, self.next_button):
            button.bind("<ButtonPress-1>", self._transport_press)
            button.bind("<ButtonRelease-1>", self._transport_release)
        for widget in (self, self.container, self.art_label, self.title_label, self.artist_label, self.waveform_canvas, self.lyrics_text, self.controls,
                       self.previous_button, self.play_pause_button, self.next_button, self.chevron_button,
                       self.volume_frame, self.volume_button, self.volume_scale, self.volume_percent):
            widget.bind("<Enter>", self._pointer_enter)
            widget.bind("<Leave>", self._pointer_leave)
        self.waveform_canvas.bind("<Leave>", self._waveform_leave, add="+")
        self.art_label.bind("<Double-Button-1>", lambda _event: self.open_main_player())
        self._apply_topmost()
        self.attributes("-alpha", self._opacity)
        self._apply_scale(request_art=False)
        self._unsubscribe = controller.subscribe_state(self._on_state)
        self._unsubscribe_position = controller.subscribe_position(self._on_position)
        self._unsubscribe_lyrics_updates = lyrics.subscribe_updates(self._on_shared_lyrics)

    @property
    def layout_settings(self) -> dict[str, object]:
        return dict(self._layout)

    @property
    def edit_layout_enabled(self) -> bool:
        return self._edit_layout

    @staticmethod
    def _validated_order(value: object, default: tuple[str, str]) -> tuple[str, str]:
        if isinstance(value, (list, tuple)) and len(value) == 2 and tuple(value) in (default, default[::-1]):
            return tuple(value)
        return default

    @staticmethod
    def _shorten(value: str, limit: int = 29) -> str:
        return value if len(value) <= limit else value[: limit - 1] + "…"

    @staticmethod
    def _normalized_opacity(value: object) -> float:
        try:
            opacity = float(value)
        except (TypeError, ValueError):
            return 1.0
        return max(0.6, min(1.0, opacity)) if opacity == opacity else 1.0

    def _dimensions(self) -> tuple[int, int, int]:
        height = self.HEIGHT + (28 if not self._collapsed and (self._waveform_enabled or self._lyrics_enabled) else 0)
        height += (72 if self._show_waveform() else 0) + (128 if self._show_lyrics() else 0)
        return round(self.WIDTH * self._scale), round(height * self._scale), round(self.ART_SIZE * self._scale)

    def _show_waveform(self) -> bool:
        return self._waveform_enabled and not self._collapsed

    def _show_lyrics(self) -> bool:
        return self._lyrics_enabled and not self._collapsed

    @property
    def presentation_mode(self) -> str:
        return {(False, False): "Compact", (True, False): "Standard",
                (True, True): "Full"}.get((self._waveform_enabled, self._lyrics_enabled), "Custom")

    def set_presentation_mode(self, mode: str) -> None:
        options = {"Compact": (False, False), "Standard": (True, False), "Full": (True, True)}
        if mode not in options:
            return
        waveform, lyrics = options[mode]
        self.set_waveform_visible(waveform)
        self.set_lyrics_visible(lyrics)
        if self._collapsed and mode != "Compact":
            self.toggle_collapse()
        self._update_mode_menu()

    def _update_mode_menu(self) -> None:
        self._mode_menu.entryconfigure(0, label=f"Current: {self.presentation_mode}")

    def toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        self.chevron_button.configure(text="⌄" if self._collapsed else "⌃")
        self._apply_scale(request_art=False)
        self._clamp_to_monitor()
        if not self._collapsed and self.state() != "withdrawn":
            state = self._controller.snapshot()
            self._request_waveform(state)
            self._request_lyrics(state)
            self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))
        self._persist_layout()

    def _apply_scale(self, *, request_art: bool = True) -> None:
        width, height, art_size = self._dimensions()
        margin = round(12 * self._scale)
        art_left = self._header_order[0] == "art"
        art_x = margin if art_left else width - margin - art_size
        text_x = round(98 * self._scale) if art_left else margin
        text_width = width - text_x - margin
        if not art_left:
            text_width = art_x - text_x - round(14 * self._scale)
        self.geometry(f"{width}x{height}+{self.winfo_x()}+{self.winfo_y()}")
        self.art_label.place(x=art_x, y=margin, width=art_size, height=art_size)
        self.title_label.place(x=text_x, y=round(24 * self._scale), width=text_width, height=round(26 * self._scale))
        self.artist_label.place(x=text_x, y=round(44 * self._scale), width=text_width, height=round(17 * self._scale))
        self.chevron_button.place(x=width - round(28 * self._scale), y=round(6 * self._scale),
                                  width=round(20 * self._scale), height=round(20 * self._scale))
        if self.controls.winfo_manager():
            self.controls.place(x=text_x, y=round(62 * self._scale))
        self.art_label.configure(font=("Segoe UI", max(7, round(8 * self._scale))))
        self.title_label.configure(font=("Segoe UI", max(8, round(11 * self._scale)), "bold"))
        self.artist_label.configure(font=("Segoe UI", max(7, round(9 * self._scale))))
        for button in (self.previous_button, self.play_pause_button, self.next_button):
            button.configure(font=("Segoe UI Symbol", max(7, round(9 * self._scale))))
        lower_positions: dict[str, int] = {}
        lower_y = self.HEIGHT + (28 if not self._collapsed and (self._waveform_enabled or self._lyrics_enabled) else 0)
        for module in self._lower_order:
            if module == "waveform" and self._show_waveform():
                lower_positions[module] = lower_y
                lower_y += 72
            elif module == "lyrics" and self._show_lyrics():
                lower_positions[module] = lower_y
                lower_y += 128
        if self._show_waveform():
            self._waveform_width = width - 2 * margin
            self.waveform_canvas.place(x=margin, y=round((lower_positions["waveform"] + 12) * self._scale),
                                       width=self._waveform_width, height=round(48 * self._scale))
            if self._waveform_peaks is not None:
                self._draw_waveform()
            elif self._fallback_progress_item is not None:
                self._draw_unavailable_waveform()
        else:
            self.waveform_canvas.place_forget()
        if self._show_lyrics():
            lyrics_y = lower_positions["lyrics"] + 8
            self.lyrics_text.place(x=margin, y=round(lyrics_y * self._scale),
                                   width=width - 2 * margin, height=round(112 * self._scale))
        else:
            self.lyrics_text.place_forget()
        self.lyrics_text.configure(font=("Segoe UI", max(8, round(9 * self._scale))))
        self.lyrics_text.tag_configure("current_lyric", font=("Segoe UI", max(8, round(10 * self._scale)), "bold"))
        if not self._collapsed and (self._waveform_enabled or self._lyrics_enabled):
            self.volume_frame.place(x=text_x, y=round(92 * self._scale),
                                    width=width - text_x - margin, height=round(22 * self._scale))
        else:
            self.volume_frame.place_forget()
        if request_art:
            self._art_identity = None
            if self.state() != "withdrawn":
                self._on_state(self._controller.snapshot())

    def _monitors(self) -> list[MonitorWorkArea]:
        monitors = self._monitor_provider()
        if monitors:
            return monitors
        return [MonitorWorkArea("PRIMARY", 0, 0, self.winfo_screenwidth(), self.winfo_screenheight(), is_primary=True)]

    def _rect(self) -> Rect:
        width, height, _ = self._dimensions()
        return Rect(self.winfo_x(), self.winfo_y(), width, height)

    def _set_rect(self, rect: Rect) -> None:
        self.geometry(f"{rect.width}x{rect.height}+{rect.x}+{rect.y}")
        self.update_idletasks()

    def _clamp_to_monitor(self) -> MonitorWorkArea:
        rect = self._rect()
        monitor = monitor_for_rect(rect, self._monitors())
        self._set_rect(clamp_rect(rect, monitor))
        return monitor

    def _persist_layout(self) -> None:
        if self._closed or not self._placement_initialized:
            return
        monitor = self._clamp_to_monitor()
        self._layout = save_layout(self._rect(), monitor, scale=self._scale)
        self._layout.update({"topmost": self._topmost, "locked": self._locked,
                              "opacity": self._opacity, "waveform_visible": self._waveform_enabled,
                              "lyrics_visible": self._lyrics_enabled, "collapsed": self._collapsed,
                              "header_order": list(self._header_order), "lower_order": list(self._lower_order)})
        if self._on_layout_changed is not None:
            self._on_layout_changed(self.layout_settings)

    def set_topmost(self, value: bool) -> None:
        self._topmost = bool(value)
        self._topmost_var.set(self._topmost)
        self._apply_topmost()
        self._persist_layout()

    def _apply_topmost(self) -> None:
        self.attributes("-topmost", self._topmost)

    def set_locked(self, value: bool) -> None:
        self._locked = bool(value)
        self._locked_var.set(self._locked)
        self._persist_layout()

    def set_edit_layout(self, enabled: bool) -> None:
        self._edit_layout = bool(enabled)
        self._edit_layout_var.set(self._edit_layout)
        self._drag_origin = None
        self._drag_module = None
        color = "#65c8ff" if self._edit_layout else "#2e2e2e"
        thickness = 2 if self._edit_layout else 0
        for widget in (self.art_label, self.title_label, self.artist_label,
                       self.waveform_canvas, self.lyrics_text):
            widget.configure(highlightbackground=color, highlightthickness=thickness,
                             cursor="fleur" if self._edit_layout else ("arrow" if widget is self.lyrics_text else ""))
        self.container.configure(highlightbackground=color if self._edit_layout else "#555555")

    def reset_layout(self) -> None:
        self._header_order = ("art", "metadata")
        self._lower_order = ("waveform", "lyrics")
        self.set_edit_layout(False)
        self._apply_scale(request_art=False)
        self._clamp_to_monitor()
        self._persist_layout()

    def set_scale(self, value: float) -> None:
        scale = clamp_scale(value)
        if scale == self._scale:
            return
        self._scale = scale
        self._apply_scale()
        self._clamp_to_monitor()
        self._persist_layout()

    def set_opacity(self, value: float) -> None:
        self._opacity = self._normalized_opacity(value)
        self.attributes("-alpha", self._opacity)
        self._persist_layout()

    def set_waveform_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if visible == self._waveform_enabled:
            return
        self._waveform_enabled = visible
        self._waveform_var.set(visible)
        self._update_mode_menu()
        if not visible:
            self._clear_waveform()
        self._apply_scale(request_art=False)
        self._clamp_to_monitor()
        if self._show_waveform() and self.state() != "withdrawn":
            self._request_waveform(self._controller.snapshot())
        self._persist_layout()

    def set_lyrics_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if visible == self._lyrics_enabled:
            return
        self._lyrics_enabled = visible
        self._lyrics_var.set(visible)
        self._update_mode_menu()
        if not visible:
            self._clear_lyrics()
        self._apply_scale(request_art=False)
        self._clamp_to_monitor()
        if self._show_lyrics() and self.state() != "withdrawn":
            self._request_lyrics(self._controller.snapshot())
        self._persist_layout()

    def _set_lyrics_text(self, content: str) -> None:
        self.lyrics_text.configure(state="normal")
        self.lyrics_text.delete("1.0", "end")
        self.lyrics_text.insert("1.0", content)
        self.lyrics_text.tag_remove("lyrics_action", "1.0", "end")
        if "Search Again for Lyrics" in content:
            self.lyrics_text.tag_add("lyrics_action", "2.0", "2.end")
        self.lyrics_text.configure(state="disabled")

    @staticmethod
    def _track_offset_key(track) -> str:
        raw = f"{track.normalized_path}\0{track.file_size}\0{track.mtime_ns}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _load_lyric_offset(self, track) -> None:
        try:
            value = float(self._lyric_offsets.get(self._track_offset_key(track), 0.0))
        except (TypeError, ValueError):
            value = 0.0
        self._lyric_offset = max(-5.0, min(5.0, value)) if math.isfinite(value) else 0.0

    def adjust_lyrics_offset(self, delta: float) -> None:
        state = self._controller.snapshot()
        if state.track is None:
            return
        self._lyric_offset = max(-5.0, min(5.0, round(self._lyric_offset + delta, 1)))
        key = self._track_offset_key(state.track)
        if self._lyric_offset:
            self._lyric_offsets[key] = self._lyric_offset
        else:
            self._lyric_offsets.pop(key, None)
        if self._on_lyric_offsets_changed:
            self._on_lyric_offsets_changed(dict(self._lyric_offsets))
        self._lyric_index = -2
        self._update_lyric_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))

    def reset_lyrics_offset(self) -> None:
        self.adjust_lyrics_offset(-self._lyric_offset)

    def apply_lyric_offsets(self, offsets: Mapping[str, float]) -> None:
        self._lyric_offsets = dict(offsets)
        state = self._controller.snapshot()
        if state.track is not None:
            self._load_lyric_offset(state.track)
            self._lyric_index = -2
            self._update_lyric_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))

    def _on_shared_lyrics(self, track, result: LyricsResult) -> None:
        state = self._controller.snapshot()
        if (self._closed or not self._show_lyrics() or state.track is None
                or track.normalized_path != state.track.normalized_path
                or track.file_size != state.track.file_size or track.mtime_ns != state.track.mtime_ns):
            return
        self._lyric_lines = result.lines
        self._lyric_index = -2
        self._lyric_targets.clear()
        if result.lines:
            self._update_lyric_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))
        else:
            self._set_lyrics_text("Unsynced lyrics\n\n" + result.plain_text)

    def _render_synced_lyrics(self, index: int) -> None:
        lines = self._lyric_lines
        previous = lines[index - 1] if index > 0 else None
        current = lines[index] if index >= 0 else None
        following = lines[index + 1] if index + 1 < len(lines) else None
        self._lyric_targets = {row: line for row, line in ((1, previous), (2, current), (3, following)) if line}
        self._set_lyrics_text("\n".join(line.text if line else "" for line in (previous, current, following)))
        self.lyrics_text.tag_remove("current_lyric", "1.0", "end")
        self.lyrics_text.tag_remove("secondary_lyric", "1.0", "end")
        self.lyrics_text.tag_add("secondary_lyric", "1.0", "1.end")
        self.lyrics_text.tag_add("current_lyric", "2.0", "2.end")
        self.lyrics_text.tag_add("secondary_lyric", "3.0", "3.end")

    def _lyric_click(self, event: tk.Event) -> str | None:
        if self._edit_layout:
            self._start_drag(event)
            return "break"
        if not self._lyric_targets:
            row = int(self.lyrics_text.index(f"@{event.x},{event.y}").split(".")[0])
            if row == 2 and self.lyrics_text.tag_ranges("lyrics_action"):
                self.search_again_lyrics()
                return "break"
            return None
        row = int(self.lyrics_text.index(f"@{event.x},{event.y}").split(".")[0])
        line = self._lyric_targets.get(row)
        if line is not None:
            if not self._controller.seek(line.time_s):
                state = self._controller.snapshot()
                self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))
            return "break"
        return None

    def _clear_lyrics(self) -> None:
        self._lyrics.cancel(self._lyrics_request)
        self._lyrics_request = None
        self._lyrics_identity = None
        self._lyrics_serial += 1
        self._lyric_lines = ()
        self._lyric_index = -2
        self._lyric_targets.clear()
        self._set_lyrics_text("")

    def _request_lyrics(self, state: PlaybackSnapshot, *, force_online: bool = False) -> None:
        if not self._show_lyrics() or self.state() == "withdrawn":
            return
        track = state.track
        if track is None:
            self._clear_lyrics()
            return
        identity = (state.track_generation, track.normalized_path, track.file_size, track.mtime_ns)
        if identity == self._lyrics_identity and not force_online:
            return
        if force_online:
            self._lyrics.cancel(self._lyrics_request)
            self._lyrics_request = None
            self._lyrics_serial += 1
        else:
            self._clear_lyrics()
        self._lyrics_identity = identity
        self._load_lyric_offset(track)
        serial = self._lyrics_serial
        if not force_online:
            self._set_lyrics_text("Finding lyrics…")

        def delivered(result: LyricsResult) -> None:
            if (self._closed or not self._show_lyrics() or self.state() == "withdrawn"
                    or identity != self._lyrics_identity or serial != self._lyrics_serial
                    or state.track_generation != self._controller.snapshot().track_generation):
                return
            self._lyrics_request = None
            if force_online and result.status != "found":
                if not self._lyric_lines and not self.lyrics_text.get("1.0", "end").strip().startswith("Unsynced lyrics"):
                    self._set_lyrics_text("Online search temporarily unavailable\nSearch Again for Lyrics"
                                          if result.status in ("error", "rate_limited") else
                                          "No lyrics found\nSearch Again for Lyrics")
                return
            self._lyric_lines = result.lines if result.status == "found" else ()
            self._lyric_index = -2
            self._lyric_targets.clear()
            if result.status == "found":
                content = "" if result.lines else "Unsynced lyrics\n\n" + result.plain_text
            elif result.status == "instrumental":
                content = "Instrumental track"
            elif result.status == "rate_limited":
                content = "Online search temporarily unavailable"
            elif result.status == "error":
                content = "Could not load lyrics"
            else:
                content = "No lyrics found\nSearch Again for Lyrics"
            self._set_lyrics_text(content)
            if self._lyric_lines:
                current = self._controller.snapshot()
                self._update_lyric_position(PositionUpdate(current.track_generation, current.position_s, current.duration_s))

        if force_online:
            self._lyrics_request = self._lyrics.search_again(track, delivered)
        else:
            self._lyrics_request = self._lyrics.request(track, delivered)

    def search_again_lyrics(self) -> None:
        if not self._closed and self._show_lyrics() and self.state() != "withdrawn":
            self._request_lyrics(self._controller.snapshot(), force_online=True)

    def choose_lyrics_match(self) -> None:
        state = self._controller.snapshot()
        if state.track is None or not self._show_lyrics():
            return
        identity = self._lyrics_identity
        generation = state.track_generation
        serial = self._lyrics_serial

        def candidates_ready(candidates: tuple[dict, ...]) -> None:
            if (self._closed or identity != self._lyrics_identity or serial != self._lyrics_serial
                    or generation != self._controller.snapshot().track_generation):
                return
            dialog = tk.Toplevel(self)
            dialog.title("Choose Lyrics Match")
            dialog.configure(bg="#2e2e2e")
            dialog.transient(self)
            items = tk.Listbox(dialog, width=58, height=min(8, max(2, len(candidates))),
                               bg="#202020", fg="#eeeeee", selectbackground="#38769b")
            items.pack(fill="both", expand=True, padx=10, pady=10)
            for candidate in candidates:
                kind = "Timed" if candidate.get("syncedLyrics") else "Plain"
                duration = self._format_time(float(candidate.get("duration") or 0))
                items.insert("end", f"{candidate.get('trackName', '')} — {candidate.get('artistName', '')}"
                            f" · {candidate.get('albumName', '')} · {duration}  [{kind}]")
            if candidates:
                items.selection_set(0)
            else:
                items.insert("end", "No matching lyrics found or online search unavailable")

            def selected(_event=None) -> None:
                choice = items.curselection()
                if not choice:
                    return
                candidate = candidates[choice[0]]
                dialog.destroy()
                if serial != self._lyrics_serial:
                    return
                self._lyrics.cancel(self._lyrics_request)
                self._lyrics_request = None
                self._lyrics_serial += 1
                choice_serial = self._lyrics_serial
                self._lyrics.select_candidate(state.track, candidate,
                                              lambda result: self._apply_chosen_lyrics(result, identity, generation, choice_serial))

            tk.Button(dialog, text="Use Match", command=selected).pack(pady=(0, 10))
            items.bind("<Double-Button-1>", selected)
        self._lyrics.search_candidates(state.track, candidates_ready)

    def _apply_chosen_lyrics(self, result: LyricsResult, identity: tuple[object, ...] | None,
                             generation: int, serial: int) -> None:
        if (self._closed or identity != self._lyrics_identity or serial != self._lyrics_serial
                or generation != self._controller.snapshot().track_generation):
            return
        if result.status != "found":
            return
        self._lyric_lines = result.lines
        self._lyric_index = -2
        self._lyric_targets.clear()
        if result.lines:
            state = self._controller.snapshot()
            self._update_lyric_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))
        else:
            self._set_lyrics_text("Unsynced lyrics\n\n" + result.plain_text)

    def _update_lyric_position(self, update: PositionUpdate) -> None:
        if not self._show_lyrics() or not self._lyric_lines:
            return
        if update.track_generation != self._controller.snapshot().track_generation:
            return
        index = active_line_index(self._lyric_lines, update.position_s + self._lyric_offset)
        if index == self._lyric_index:
            return
        self._lyric_index = index
        self._render_synced_lyrics(index)

    def _clear_waveform(self) -> None:
        self._waveforms.cancel(self._waveform_request)
        self._waveform_request = None
        self._waveform_identity = None
        self._waveform_peaks = None
        self.waveform_bars.clear()
        self._filled_bars = 0
        self._playhead_item = None
        self._fallback_progress_item = None
        self._hover_item = None
        self._seek_preview = None
        self.waveform_canvas.delete("all")

    def _request_waveform(self, state: PlaybackSnapshot) -> None:
        if not self._show_waveform() or self.state() == "withdrawn":
            return
        track = state.track
        if track is None:
            self._clear_waveform()
            return
        identity = (state.track_generation, track.normalized_path, track.file_size, track.mtime_ns)
        if identity == self._waveform_identity:
            return
        self._clear_waveform()
        self._waveform_identity = identity
        self.waveform_canvas.create_text(8, 24, anchor="w", text="Generating waveform…", fill="#aaaaaa", tags="placeholder")

        def delivered(peaks: tuple[float, ...] | None) -> None:
            if self._closed or not self._show_waveform() or self.state() == "withdrawn" or identity != self._waveform_identity:
                return
            self._waveform_request = None
            if peaks is None:
                self._draw_unavailable_waveform()
                return
            self._waveform_peaks = peaks
            self._draw_waveform()

        self._waveform_request = self._waveforms.request(track.path, track.file_size, track.mtime_ns, delivered)

    def _waveform_plot_geometry(self) -> tuple[int, int, int]:
        width = max(1, self._waveform_width)
        left, right = 8, max(9, width - 8)
        return left, right, max(1, right - left)

    def _draw_unavailable_waveform(self) -> None:
        self.waveform_canvas.delete("all")
        self.waveform_bars.clear()
        self._hover_item = None
        left, right, _ = self._waveform_plot_geometry()
        self.waveform_canvas.create_line(left, 23, right, 23, fill="#777777", width=2, tags="fallback_base")
        self._fallback_progress_item = self.waveform_canvas.create_line(left, 23, left, 23, fill="#65c8ff", width=2)
        self._playhead_item = self.waveform_canvas.create_line(left, 16, left, 30, fill="#ffffff", width=1)
        self.waveform_canvas.create_text(8, 40, anchor="w", text="Waveform unavailable", fill="#aaaaaa")
        self.waveform_canvas.create_text(8, 48, anchor="sw", text=self.time_var.get(), fill="#bbbbbb", tags="time")
        state = self._controller.snapshot()
        self._show_waveform_position(state.position_s, state.duration_s)

    def _waveform_time_at(self, x: float, duration: float) -> float:
        left, _, width = self._waveform_plot_geometry()
        return max(0.0, min(1.0, (x - left) / width)) * duration

    @staticmethod
    def _format_time(seconds: float) -> str:
        total = max(0, int(seconds))
        return f"{total // 60}:{total % 60:02d}"

    def _waveform_press(self, event: tk.Event) -> str:
        if self._edit_layout:
            self._start_drag(event)
            return "break"
        state = self._controller.snapshot()
        if state.track is not None and state.duration_s > 0 and state.status != "stopped":
            self._seek_generation = state.track_generation
            self._seek_preview = self._waveform_time_at(event.x, state.duration_s)
            self._show_waveform_position(self._seek_preview, state.duration_s)
        return "break"

    def _waveform_motion(self, event: tk.Event) -> str:
        if self._edit_layout:
            self._drag(event)
            return "break"
        state = self._controller.snapshot()
        if self._seek_preview is not None and state.track_generation == self._seek_generation:
            self._seek_preview = self._waveform_time_at(event.x, state.duration_s)
            self._show_waveform_position(self._seek_preview, state.duration_s)
        return "break"

    def _waveform_release(self, event: tk.Event) -> str:
        if self._edit_layout:
            self._finish_drag(event)
            return "break"
        state = self._controller.snapshot()
        preview = self._seek_preview
        generation = self._seek_generation
        self._seek_preview = None
        self._seek_generation = None
        if preview is not None and state.track_generation == generation:
            target = self._waveform_time_at(event.x, state.duration_s)
            self._controller.seek(target)
        confirmed = self._controller.snapshot()
        self._on_position(PositionUpdate(confirmed.track_generation, confirmed.position_s, confirmed.duration_s))
        return "break"

    def _waveform_hover(self, event: tk.Event) -> None:
        state = self._controller.snapshot()
        if state.duration_s <= 0 or self._seek_preview is not None:
            return
        target = self._waveform_time_at(event.x, state.duration_s)
        if self._hover_item is None:
            self._hover_item = self.waveform_canvas.create_text(event.x, 5, anchor="n", fill="#dddddd")
        self.waveform_canvas.coords(self._hover_item, event.x, 5)
        self.waveform_canvas.itemconfigure(self._hover_item, text=self._format_time(target))

    def _waveform_leave(self, _event: tk.Event) -> None:
        if self._hover_item is not None:
            self.waveform_canvas.itemconfigure(self._hover_item, text="")

    def _show_waveform_position(self, position: float, duration: float) -> None:
        self.time_var.set(f"{self._format_time(position)} / {self._format_time(duration) if duration > 0 else '--:--'}")
        self.waveform_canvas.itemconfigure("time", text=self.time_var.get())
        left, _, width = self._waveform_plot_geometry()
        fraction = max(0.0, min(1.0, position / duration)) if duration > 0 else 0.0
        if self._fallback_progress_item is not None:
            self.waveform_canvas.coords(self._fallback_progress_item, left, 23, left + fraction * width, 23)
        if self._playhead_item is not None:
            x = left + fraction * width
            self.waveform_canvas.coords(self._playhead_item, x, 4, x, 34)
        if not self.waveform_bars:
            return
        count = int(fraction * len(self.waveform_bars))
        if count > self._filled_bars:
            for item in self.waveform_bars[self._filled_bars:count]:
                self.waveform_canvas.itemconfigure(item, fill="#65c8ff")
        elif count < self._filled_bars:
            for item in self.waveform_bars[count:self._filled_bars]:
                self.waveform_canvas.itemconfigure(item, fill="#777777")
        self._filled_bars = count

    def _draw_waveform(self) -> None:
        peaks = self._waveform_peaks
        if peaks is None:
            return
        self.waveform_canvas.delete("all")
        self.waveform_bars.clear()
        self._filled_bars = 0
        self._fallback_progress_item = None
        left, _, width = self._waveform_plot_geometry()
        height = round(48 * self._scale)
        center = height / 2
        for index, peak in enumerate(peaks):
            x = left + (index + 0.5) * width / len(peaks)
            half_height = max(1.0, peak * (height / 2 - 4))
            item = self.waveform_canvas.create_line(x, center - half_height, x, center + half_height,
                                                    fill="#777777", width=max(1, width / len(peaks) * 0.65))
            self.waveform_bars.append(item)
        self._playhead_item = self.waveform_canvas.create_line(left, 4, left, 34, fill="#ffffff", width=1)
        self.waveform_canvas.create_text(left, height - 4, anchor="sw", fill="#bbbbbb", text=self.time_var.get(), tags="time")
        state = self._controller.snapshot()
        self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))

    def _on_position(self, update: PositionUpdate) -> None:
        if self._closed:
            return
        self._update_lyric_position(update)
        if update.track_generation != self._controller.snapshot().track_generation:
            return
        self._last_position = update.position_s
        if self._seek_preview is not None:
            return
        self._show_waveform_position(update.position_s, update.duration_s)
        self.waveform_canvas.itemconfigure("time", text=self.time_var.get())
        if not self._show_waveform() or not self.waveform_bars:
            return

    def open_main_player(self) -> None:
        root = self.master
        if root is None:
            return
        root.deiconify()
        root.lift()
        root.focus_force()

    def _set_volume_from_slider(self, value: str) -> None:
        if not self._syncing_volume:
            self._controller.set_volume(float(value))

    def _volume_wheel(self, event: tk.Event) -> str:
        self._controller.adjust_volume(0.05 if event.delta > 0 else -0.05)
        return "break"

    def _transport_press(self, _event: tk.Event) -> None:
        self._transport_pressed = True

    def _transport_release(self, _event: tk.Event) -> None:
        self._transport_pressed = False

    def _sync_volume(self, state: PlaybackSnapshot) -> None:
        self._syncing_volume = True
        try:
            self.volume_var.set(state.volume)
        finally:
            self._syncing_volume = False
        self.volume_percent.configure(text=f"{round(state.volume * 100)}%")
        self.volume_button.configure(text="🔇" if state.is_muted else "🔈" if state.volume == 0 else "🔊")

    def _pointer_enter(self, _event: tk.Event) -> None:
        if self._closed or self.state() == "withdrawn":
            return
        self.controls.place(x=self.title_label.winfo_x(), y=round(62 * self._scale))

    def _pointer_leave(self, event: tk.Event) -> None:
        if self._closed:
            return
        x = event.x_root
        y = event.y_root
        if not (self.winfo_rootx() <= x < self.winfo_rootx() + self.winfo_width()
                and self.winfo_rooty() <= y < self.winfo_rooty() + self.winfo_height()):
            if not self._transport_pressed and self.focus_get() not in (self.previous_button, self.play_pause_button, self.next_button):
                self.controls.place_forget()

    def _show_layout_menu(self, event: tk.Event) -> None:
        if not self._closed:
            self._layout_menu.tk_popup(event.x_root, event.y_root)

    def _start_drag(self, event: tk.Event) -> None:
        if self._edit_layout:
            self._drag_module = self._module_for_widget(event.widget)
            return "break"
        if not self._locked:
            self._drag_origin = (event.x_root, event.y_root, self.winfo_x(), self.winfo_y())

    def _drag(self, event: tk.Event) -> None:
        if self._edit_layout:
            return "break"
        if self._drag_origin is None or self._locked:
            return
        start_x, start_y, window_x, window_y = self._drag_origin
        width, height, _ = self._dimensions()
        self.geometry(f"{width}x{height}+{window_x + event.x_root - start_x}+{window_y + event.y_root - start_y}")

    def _finish_drag(self, event: tk.Event) -> None:
        if self._edit_layout:
            source = self._drag_module
            self._drag_module = None
            target = self._module_at(event.x_root, event.y_root)
            if source != target and source in self._header_order and target in self._header_order:
                self._header_order = (self._header_order[1], self._header_order[0])
            elif source != target and source in self._lower_order and target in self._lower_order:
                self._lower_order = (self._lower_order[1], self._lower_order[0])
            else:
                return "break"
            self._apply_scale(request_art=False)
            self._persist_layout()
            return "break"
        if self._drag_origin is not None and not self._locked:
            self._persist_layout()
        self._drag_origin = None

    def _module_for_widget(self, widget: tk.Widget) -> str | None:
        if widget is self.art_label:
            return "art"
        if widget in (self.title_label, self.artist_label):
            return "metadata"
        if widget is self.waveform_canvas:
            return "waveform"
        if widget is self.lyrics_text:
            return "lyrics"
        return None

    def _module_at(self, x: int, y: int) -> str | None:
        targets = (("art", self.art_label), ("metadata", self.title_label),
                   ("metadata", self.artist_label),
                   ("waveform", self.waveform_canvas), ("lyrics", self.lyrics_text))
        for name, widget in targets:
            if not widget.winfo_ismapped():
                continue
            if (widget.winfo_rootx() <= x < widget.winfo_rootx() + widget.winfo_width()
                    and widget.winfo_rooty() <= y < widget.winfo_rooty() + widget.winfo_height()):
                return name
        return None

    def _schedule_monitor_check(self) -> None:
        if not self._closed and self._monitor_check_job is None and self.state() != "withdrawn":
            self._monitor_check_job = self.after(self.MONITOR_POLL_MS, self._check_monitor)

    def _cancel_transition(self) -> None:
        if self._transition_job is not None:
            self.after_cancel(self._transition_job)
            self._transition_job = None
        self.title_label.configure(fg="#ffffff")
        self.artist_label.configure(fg="#cfcfcf")

    def _start_transition(self) -> None:
        self._cancel_transition()
        self.title_label.configure(fg="#8c8c8c")
        self.artist_label.configure(fg="#858585")
        colors = (("#b2b2b2", "#a5a5a5"), ("#dedede", "#bcbcbc"), ("#ffffff", "#cfcfcf"))

        def step(index: int) -> None:
            self._transition_job = None
            if self._closed or self.state() == "withdrawn":
                return
            self.title_label.configure(fg=colors[index][0])
            self.artist_label.configure(fg=colors[index][1])
            if index + 1 < len(colors):
                self._transition_job = self.after(45, step, index + 1)

        self._transition_job = self.after(45, step, 0)

    def _check_monitor(self) -> None:
        self._monitor_check_job = None
        if self._closed or self.state() == "withdrawn":
            return
        previous = self._rect()
        self._clamp_to_monitor()
        if self._rect() != previous:
            self._persist_layout()
        self._schedule_monitor_check()

    def _on_state(self, state: PlaybackSnapshot) -> None:
        if self._closed:
            return
        track = state.track
        self._sync_volume(state)
        self.play_pause_button.configure(text="⏸" if state.status == "playing" else "▶")
        if state.track_generation != self._resource_generation:
            self._resource_generation = state.track_generation
            self._seek_preview = None
            self._clear_art()
            self._clear_waveform()
            self._clear_lyrics()
        if track is None:
            self._cancel_transition()
            self.title_var.set("Nothing playing")
            self.artist_var.set("")
            self._clear_art()
            self._clear_waveform()
            self._clear_lyrics()
            return
        self.title_var.set(self._shorten(track.display_title))
        self.artist_var.set(self._shorten(track.artist or "Unknown artist"))
        self._load_lyric_offset(track)
        if self.state() != "withdrawn":
            if state.track_generation != self._last_transition_generation:
                self._last_transition_generation = state.track_generation
                self._start_transition()
            self._request_art(state)
            self._request_waveform(state)
            self._request_lyrics(state)

    def _clear_art(self) -> None:
        self._artwork.cancel(self._art_request)
        self._art_request = None
        self._art_identity = None
        self._photo = None
        self.art_label.configure(image="", text="No art")

    def _request_art(self, state: PlaybackSnapshot) -> None:
        track = state.track
        if track is None:
            self._clear_art()
            return
        _, _, art_size = self._dimensions()
        identity = (state.track_generation, track.normalized_path, track.file_size, track.mtime_ns, art_size)
        if identity == self._art_identity:
            return
        self._clear_art()
        self._art_identity = identity
        self.art_label.configure(text="Loading…")

        def delivered(rendered: bytes | None) -> None:
            if self._closed or self.state() == "withdrawn" or identity != self._art_identity:
                return
            if not rendered:
                self.art_label.configure(image="", text="No art")
                return
            try:
                self._photo = tk.PhotoImage(data=base64.b64encode(rendered).decode("ascii"))
                self.art_label.configure(image=self._photo, text="")
            except tk.TclError:
                self._photo = None
                self.art_label.configure(image="", text="No art")

        self._art_request = self._artwork.request(track.path, track.file_size, track.mtime_ns, art_size, delivered)

    def show(self) -> None:
        if self._closed:
            return
        if not self._placement_initialized:
            width, height, _ = self._dimensions()
            self._set_rect(restore_rect(self._layout, self._monitors(), width=width, height=height))
            self._placement_initialized = True
        else:
            self._clamp_to_monitor()
        self.deiconify()
        self._apply_topmost()
        self._on_state(self._controller.snapshot())
        self._persist_layout()
        self._schedule_monitor_check()

    def hide(self) -> None:
        if self._closed:
            return
        if self._edit_layout:
            self.set_edit_layout(False)
        if self._monitor_check_job is not None:
            self.after_cancel(self._monitor_check_job)
            self._monitor_check_job = None
        self.withdraw()
        self._cancel_transition()
        self.controls.place_forget()
        self._clear_art()
        self._clear_waveform()
        self._clear_lyrics()

    def close(self) -> None:
        if self._closed:
            return
        self._unsubscribe()
        self._unsubscribe_position()
        self._unsubscribe_lyrics_updates()
        self.hide()
        self._closed = True
        self.destroy()
