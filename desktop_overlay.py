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
from playback_controller import PlaybackController, PlaybackSnapshot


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
        self._on_layout_changed = on_layout_changed
        self._monitor_provider = monitor_provider
        self._layout = dict(initial_layout or {})
        self._scale = clamp_scale(self._layout.get("scale", DEFAULT_SCALE))
        self._topmost = bool(self._layout.get("topmost", True))
        self._locked = bool(self._layout.get("locked", False))
        self._opacity = self._normalized_opacity(self._layout.get("opacity", 1.0))
        self._placement_initialized = False
        self._monitor_check_job: str | None = None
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
        scale_menu = tk.Menu(self._layout_menu, tearoff=0, bg="#2e2e2e", fg="#ffffff", activebackground="#555555", activeforeground="#ffffff")
        for label, scale in (("Small", 0.75), ("Normal", 1.0), ("Large", 1.25), ("Extra Large", 1.5)):
            scale_menu.add_command(label=label, command=lambda value=scale: self.set_scale(value))
        self._layout_menu.add_cascade(label="Scale", menu=scale_menu)
        opacity_menu = tk.Menu(self._layout_menu, tearoff=0, bg="#2e2e2e", fg="#ffffff", activebackground="#555555", activeforeground="#ffffff")
        for label, opacity in (("60%", 0.6), ("80%", 0.8), ("100%", 1.0)):
            opacity_menu.add_command(label=label, command=lambda value=opacity: self.set_opacity(value))
        self._layout_menu.add_cascade(label="Opacity", menu=opacity_menu)
        self._layout_menu.add_separator()
        self._layout_menu.add_command(label="Open Main Player", command=self.open_main_player)

        for widget in (self.container, self.art_label, self.title_label, self.artist_label):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._finish_drag)
            widget.bind("<Button-3>", self._show_layout_menu)
        for widget in (self, self.container, self.art_label, self.title_label, self.artist_label, self.controls,
                       self.previous_button, self.play_pause_button, self.next_button):
            widget.bind("<Enter>", self._pointer_enter)
            widget.bind("<Leave>", self._pointer_leave)
        self.art_label.bind("<Double-Button-1>", lambda _event: self.open_main_player())
        self._apply_topmost()
        self.attributes("-alpha", self._opacity)
        self._apply_scale(request_art=False)
        self._unsubscribe = controller.subscribe_state(self._on_state)

    @property
    def layout_settings(self) -> dict[str, object]:
        return dict(self._layout)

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
        return round(self.WIDTH * self._scale), round(self.HEIGHT * self._scale), round(self.ART_SIZE * self._scale)

    def _apply_scale(self, *, request_art: bool = True) -> None:
        width, height, art_size = self._dimensions()
        margin = round(12 * self._scale)
        text_x = round(98 * self._scale)
        text_width = width - text_x - margin
        self.geometry(f"{width}x{height}+{self.winfo_x()}+{self.winfo_y()}")
        self.art_label.place(x=margin, y=margin, width=art_size, height=art_size)
        self.title_label.place(x=text_x, y=round(24 * self._scale), width=text_width, height=round(26 * self._scale))
        self.artist_label.place(x=text_x, y=round(44 * self._scale), width=text_width, height=round(17 * self._scale))
        if self.controls.winfo_manager():
            self.controls.place(x=text_x, y=round(62 * self._scale))
        self.art_label.configure(font=("Segoe UI", max(7, round(8 * self._scale))))
        self.title_label.configure(font=("Segoe UI", max(8, round(11 * self._scale)), "bold"))
        self.artist_label.configure(font=("Segoe UI", max(7, round(9 * self._scale))))
        for button in (self.previous_button, self.play_pause_button, self.next_button):
            button.configure(font=("Segoe UI Symbol", max(7, round(9 * self._scale))))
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
        self._layout.update({"topmost": self._topmost, "locked": self._locked, "opacity": self._opacity})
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
        self.controls.place(x=round(98 * self._scale), y=round(62 * self._scale))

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
        if not self._locked:
            self._drag_origin = (event.x_root, event.y_root, self.winfo_x(), self.winfo_y())

    def _drag(self, event: tk.Event) -> None:
        if self._drag_origin is None or self._locked:
            return
        start_x, start_y, window_x, window_y = self._drag_origin
        width, height, _ = self._dimensions()
        self.geometry(f"{width}x{height}+{window_x + event.x_root - start_x}+{window_y + event.y_root - start_y}")

    def _finish_drag(self, _event: tk.Event) -> None:
        if self._drag_origin is not None and not self._locked:
            self._persist_layout()
        self._drag_origin = None

    def _schedule_monitor_check(self) -> None:
        if not self._closed and self.state() != "withdrawn":
            self._monitor_check_job = self.after(self.MONITOR_POLL_MS, self._check_monitor)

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
            self.title_var.set("Nothing playing")
            self.artist_var.set("")
            self._clear_art()
            return
        self.title_var.set(self._shorten(track.display_title))
        self.artist_var.set(self._shorten(track.artist or "Unknown artist"))
        if self.state() != "withdrawn":
            self._request_art(state)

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
        if self._monitor_check_job is not None:
            self.after_cancel(self._monitor_check_job)
            self._monitor_check_job = None
        self.withdraw()
        self.controls.place_forget()
        self._clear_art()

    def close(self) -> None:
        if self._closed:
            return
        self._unsubscribe()
        self.hide()
        self._closed = True
        self.destroy()
