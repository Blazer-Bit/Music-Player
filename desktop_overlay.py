"""Compact Now Playing view; playback and artwork remain shared services."""

from __future__ import annotations

import base64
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
        self._monitor_provider = monitor_provider
        self._layout = dict(initial_layout or {})
        self._scale = clamp_scale(self._layout.get("scale", DEFAULT_SCALE))
        self._topmost = bool(self._layout.get("topmost", True))
        self._locked = bool(self._layout.get("locked", False))
        self._opacity = self._normalized_opacity(self._layout.get("opacity", 1.0))
        self._waveform_enabled = bool(self._layout.get("waveform_visible", False))
        self._lyrics_enabled = bool(self._layout.get("lyrics_visible", False))
        self._header_order = self._validated_order(self._layout.get("header_order"), ("art", "metadata"))
        self._lower_order = self._validated_order(self._layout.get("lower_order"), ("waveform", "lyrics"))
        self._edit_layout = False
        self._drag_module: str | None = None
        self._lyrics_request: int | None = None
        self._lyrics_identity: tuple[object, ...] | None = None
        self._lyrics_serial = 0
        self._lyric_lines: tuple[LyricLine, ...] = ()
        self._lyric_index = -2
        self._waveform_request: int | None = None
        self._waveform_identity: tuple[object, ...] | None = None
        self._waveform_peaks: tuple[float, ...] | None = None
        self.waveform_bars: list[int] = []
        self._filled_bars = 0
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
        self.lyrics_text = tk.Text(self.container, bg="#202020", fg="#cfcfcf", relief="flat",
                                   wrap="word", state="disabled", cursor="arrow", takefocus=False,
                                   highlightthickness=0, padx=7, pady=4)
        self.lyrics_text.tag_configure("current_lyric", foreground="#65c8ff", font=("Segoe UI", 10, "bold"))
        self.controls = tk.Frame(self.container, bg="#2e2e2e")
        button_style = {"width": 2, "takefocus": False, "padx": 1, "pady": 0, "borderwidth": 1}
        self.previous_button = tk.Button(self.controls, text="⏮", command=controller.previous, **button_style)
        self.play_pause_button = tk.Button(self.controls, text="▶", command=controller.toggle_pause, **button_style)
        self.next_button = tk.Button(self.controls, text="⏭", command=controller.next, **button_style)
        for button in (self.previous_button, self.play_pause_button, self.next_button):
            button.pack(side="left", padx=2)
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
        opacity_menu = tk.Menu(self._layout_menu, tearoff=0, bg="#2e2e2e", fg="#ffffff", activebackground="#555555", activeforeground="#ffffff")
        for label, opacity in (("60%", 0.6), ("80%", 0.8), ("100%", 1.0)):
            opacity_menu.add_command(label=label, command=lambda value=opacity: self.set_opacity(value))
        self._layout_menu.add_cascade(label="Opacity", menu=opacity_menu)
        self._layout_menu.add_separator()
        self._layout_menu.add_command(label="Open Main Player", command=self.open_main_player)

        for widget in (self.container, self.art_label, self.title_label, self.artist_label, self.waveform_canvas, self.lyrics_text):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._finish_drag)
            widget.bind("<Button-3>", self._show_layout_menu)
        for widget in (self, self.container, self.art_label, self.title_label, self.artist_label, self.waveform_canvas, self.lyrics_text, self.controls,
                       self.previous_button, self.play_pause_button, self.next_button):
            widget.bind("<Enter>", self._pointer_enter)
            widget.bind("<Leave>", self._pointer_leave)
        self.art_label.bind("<Double-Button-1>", lambda _event: self.open_main_player())
        self._apply_topmost()
        self.attributes("-alpha", self._opacity)
        self._apply_scale(request_art=False)
        self._unsubscribe = controller.subscribe_state(self._on_state)
        self._unsubscribe_position = controller.subscribe_position(self._on_position)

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
        height = self.HEIGHT + (72 if self._waveform_enabled else 0) + (128 if self._lyrics_enabled else 0)
        return round(self.WIDTH * self._scale), round(height * self._scale), round(self.ART_SIZE * self._scale)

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
        if self.controls.winfo_manager():
            self.controls.place(x=text_x, y=round(62 * self._scale))
        self.art_label.configure(font=("Segoe UI", max(7, round(8 * self._scale))))
        self.title_label.configure(font=("Segoe UI", max(8, round(11 * self._scale)), "bold"))
        self.artist_label.configure(font=("Segoe UI", max(7, round(9 * self._scale))))
        for button in (self.previous_button, self.play_pause_button, self.next_button):
            button.configure(font=("Segoe UI Symbol", max(7, round(9 * self._scale))))
        lower_positions: dict[str, int] = {}
        lower_y = self.HEIGHT
        for module in self._lower_order:
            if module == "waveform" and self._waveform_enabled:
                lower_positions[module] = lower_y
                lower_y += 72
            elif module == "lyrics" and self._lyrics_enabled:
                lower_positions[module] = lower_y
                lower_y += 128
        if self._waveform_enabled:
            self.waveform_canvas.place(x=margin, y=round((lower_positions["waveform"] + 12) * self._scale),
                                       width=width - 2 * margin, height=round(48 * self._scale))
            if self._waveform_peaks is not None:
                self._draw_waveform()
        else:
            self.waveform_canvas.place_forget()
        if self._lyrics_enabled:
            lyrics_y = lower_positions["lyrics"] + 8
            self.lyrics_text.place(x=margin, y=round(lyrics_y * self._scale),
                                   width=width - 2 * margin, height=round(112 * self._scale))
        else:
            self.lyrics_text.place_forget()
        self.lyrics_text.configure(font=("Segoe UI", max(8, round(9 * self._scale))))
        self.lyrics_text.tag_configure("current_lyric", font=("Segoe UI", max(8, round(10 * self._scale)), "bold"))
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
                              "lyrics_visible": self._lyrics_enabled,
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
        if not visible:
            self._clear_waveform()
        self._apply_scale(request_art=False)
        self._clamp_to_monitor()
        if visible and self.state() != "withdrawn":
            self._request_waveform(self._controller.snapshot())
        self._persist_layout()

    def set_lyrics_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if visible == self._lyrics_enabled:
            return
        self._lyrics_enabled = visible
        self._lyrics_var.set(visible)
        if not visible:
            self._clear_lyrics()
        self._apply_scale(request_art=False)
        self._clamp_to_monitor()
        if visible and self.state() != "withdrawn":
            self._request_lyrics(self._controller.snapshot())
        self._persist_layout()

    def _set_lyrics_text(self, content: str) -> None:
        self.lyrics_text.configure(state="normal")
        self.lyrics_text.delete("1.0", "end")
        self.lyrics_text.insert("1.0", content)
        self.lyrics_text.configure(state="disabled")

    def _clear_lyrics(self) -> None:
        self._lyrics.cancel(self._lyrics_request)
        self._lyrics_request = None
        self._lyrics_identity = None
        self._lyrics_serial += 1
        self._lyric_lines = ()
        self._lyric_index = -2
        self._set_lyrics_text("")

    def _request_lyrics(self, state: PlaybackSnapshot, *, force_online: bool = False) -> None:
        if not self._lyrics_enabled or self.state() == "withdrawn":
            return
        track = state.track
        if track is None:
            self._clear_lyrics()
            return
        identity = (state.track_generation, track.normalized_path, track.file_size, track.mtime_ns)
        if identity == self._lyrics_identity and not force_online:
            return
        self._clear_lyrics()
        self._lyrics_identity = identity
        serial = self._lyrics_serial
        self._set_lyrics_text("Loading lyrics…")

        def delivered(result: LyricsResult) -> None:
            if (self._closed or not self._lyrics_enabled or self.state() == "withdrawn"
                    or identity != self._lyrics_identity or serial != self._lyrics_serial
                    or state.track_generation != self._controller.snapshot().track_generation):
                return
            self._lyrics_request = None
            self._lyric_lines = result.lines if result.status == "found" else ()
            self._lyric_index = -2
            if result.status == "found":
                content = "\n".join(line.text for line in result.lines) if result.lines else result.plain_text
            elif result.status == "instrumental":
                content = "Instrumental track"
            elif result.status == "rate_limited":
                content = "Lyrics provider is temporarily unavailable"
            elif result.status == "error":
                content = "Could not load lyrics"
            else:
                content = "Lyrics unavailable"
            self._set_lyrics_text(content)
            if self._lyric_lines:
                current = self._controller.snapshot()
                self._update_lyric_position(PositionUpdate(current.track_generation, current.position_s, current.duration_s))

        if force_online:
            self._lyrics_request = self._lyrics.search_again(track, delivered)
        else:
            self._lyrics_request = self._lyrics.request(track, delivered)

    def search_again_lyrics(self) -> None:
        if not self._closed and self._lyrics_enabled and self.state() != "withdrawn":
            self._request_lyrics(self._controller.snapshot(), force_online=True)

    def _update_lyric_position(self, update: PositionUpdate) -> None:
        if not self._lyrics_enabled or not self._lyric_lines:
            return
        if update.track_generation != self._controller.snapshot().track_generation:
            return
        index = active_line_index(self._lyric_lines, update.position_s)
        if index == self._lyric_index:
            return
        self._lyric_index = index
        self.lyrics_text.tag_remove("current_lyric", "1.0", "end")
        if index >= 0:
            start = f"{index + 1}.0"
            self.lyrics_text.tag_add("current_lyric", start, f"{index + 1}.end")
            self.lyrics_text.see(start)
        else:
            self.lyrics_text.see("1.0")

    def _clear_waveform(self) -> None:
        self._waveforms.cancel(self._waveform_request)
        self._waveform_request = None
        self._waveform_identity = None
        self._waveform_peaks = None
        self.waveform_bars.clear()
        self._filled_bars = 0
        self.waveform_canvas.delete("all")

    def _request_waveform(self, state: PlaybackSnapshot) -> None:
        if not self._waveform_enabled or self.state() == "withdrawn":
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
        self.waveform_canvas.create_text(8, 24, anchor="w", text="Loading waveform…", fill="#aaaaaa", tags="placeholder")

        def delivered(peaks: tuple[float, ...] | None) -> None:
            if self._closed or not self._waveform_enabled or self.state() == "withdrawn" or identity != self._waveform_identity:
                return
            self._waveform_request = None
            if peaks is None:
                self.waveform_canvas.delete("all")
                self.waveform_canvas.create_text(8, 24, anchor="w", text="Waveform unavailable", fill="#aaaaaa")
                return
            self._waveform_peaks = peaks
            self._draw_waveform()

        self._waveform_request = self._waveforms.request(track.path, track.file_size, track.mtime_ns, delivered)

    def _draw_waveform(self) -> None:
        peaks = self._waveform_peaks
        if peaks is None:
            return
        self.waveform_canvas.delete("all")
        self.waveform_bars.clear()
        self._filled_bars = 0
        width = round((self.WIDTH - 24) * self._scale)
        height = round(48 * self._scale)
        center = height / 2
        for index, peak in enumerate(peaks):
            x = (index + 0.5) * width / len(peaks)
            half_height = max(1.0, peak * (height / 2 - 4))
            item = self.waveform_canvas.create_line(x, center - half_height, x, center + half_height,
                                                    fill="#777777", width=max(1, width / len(peaks) * 0.65))
            self.waveform_bars.append(item)
        state = self._controller.snapshot()
        self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))

    def _on_position(self, update: PositionUpdate) -> None:
        if self._closed:
            return
        self._update_lyric_position(update)
        if not self._waveform_enabled or not self.waveform_bars:
            return
        if update.track_generation != self._controller.snapshot().track_generation:
            return
        count = int(max(0.0, min(1.0, update.position_s / update.duration_s)) * len(self.waveform_bars)) if update.duration_s > 0 else 0
        if count > self._filled_bars:
            for item in self.waveform_bars[self._filled_bars:count]:
                self.waveform_canvas.itemconfigure(item, fill="#65c8ff")
        elif count < self._filled_bars:
            for item in self.waveform_bars[count:self._filled_bars]:
                self.waveform_canvas.itemconfigure(item, fill="#777777")
        self._filled_bars = count

    def open_main_player(self) -> None:
        root = self.master
        if root is None:
            return
        root.deiconify()
        root.lift()
        root.focus_force()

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
        self.play_pause_button.configure(text="⏸" if state.status == "playing" else "▶")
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
        self.hide()
        self._closed = True
        self.destroy()
