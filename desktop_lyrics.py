"""Independent lyrics view of the shared controller and lyrics service."""

from __future__ import annotations

import hashlib
import math
import tkinter as tk
from tkinter import colorchooser, simpledialog
from collections.abc import Callable, Mapping

from lyrics_service import LyricsResult, LyricsService, LyricLine, active_line_index
from overlay_placement import Rect, clamp_rect, monitor_for_rect, monitor_work_areas, restore_rect, save_layout
from playback_controller import PlaybackController, PlaybackSnapshot, PositionUpdate
from widget_manager import WidgetManager


DEFAULT_APPEARANCE: dict[str, object] = {
    "mode": "Compact", "font_family": "Segoe UI", "font_size": 14,
    "text_color": "#dddddd", "active_color": "#65c8ff", "inactive_color": "#999999",
    "background_color": "#202020", "background_opacity": 1.0,
    "alignment": "center", "visible_lines": 5, "line_spacing": 5,
    "show_neighbor": True,
}
MODES = ("Compact", "Scrolling", "Karaoke")


def _number(value: object, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
        return max(low, min(high, number)) if math.isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def validate_appearance(raw: object, color_valid: Callable[[str], bool]) -> dict[str, object]:
    source = raw if isinstance(raw, dict) else {}
    result = dict(DEFAULT_APPEARANCE)
    result.update(source)  # Keep future, unknown options.
    result["mode"] = source.get("mode") if source.get("mode") in MODES else "Compact"
    family = source.get("font_family")
    result["font_family"] = family[:80] if isinstance(family, str) and family.strip() else "Segoe UI"
    result["font_size"] = round(_number(source.get("font_size"), 14, 8, 48))
    result["visible_lines"] = round(_number(source.get("visible_lines"), 5, 2, 15))
    result["line_spacing"] = round(_number(source.get("line_spacing"), 5, 0, 30))
    result["background_opacity"] = _number(source.get("background_opacity"), 1, 0, 1)
    result["alignment"] = source.get("alignment") if source.get("alignment") in ("left", "center", "right") else "center"
    result["show_neighbor"] = source.get("show_neighbor") if isinstance(source.get("show_neighbor"), bool) else True
    for key in ("text_color", "active_color", "inactive_color", "background_color"):
        value = source.get(key)
        result[key] = value if isinstance(value, str) and color_valid(value) else DEFAULT_APPEARANCE[key]
    return result


class DesktopLyrics(tk.Toplevel):
    MIN_WIDTH = 260
    MIN_HEIGHT = 90

    def __init__(self, root: tk.Tk, widget_id: str, manager: WidgetManager,
                 controller: PlaybackController, lyrics: LyricsService,
                 lyric_offsets: Mapping[str, float], on_offsets_changed: Callable[[dict[str, float]], None],
                 on_hide: Callable[[], None]) -> None:
        super().__init__(root)
        self.withdraw()
        self.widget_id, self.manager = widget_id, manager
        self.controller, self.lyrics = controller, lyrics
        self._offsets = dict(lyric_offsets)
        self._on_offsets_changed, self._on_hide = on_offsets_changed, on_hide
        self._settings = manager.get_settings(widget_id)
        self.appearance = validate_appearance(self._settings["settings"], self._valid_color)
        self._lines: tuple[LyricLine, ...] = ()
        self._result: LyricsResult | None = None
        self._identity: tuple[object, ...] | None = None
        self._request: int | None = None
        self._serial = 0
        self._active_index = -2
        self._offset = 0.0
        self._closed = False
        self._placed = False
        self._save_job: str | None = None
        self._scroll_job: str | None = None
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._resize_origin: tuple[int, int, int, int] | None = None
        self._rendered_mode: str | None = None
        self._rendered_lines: tuple[LyricLine, ...] = ()

        self.title("Desktop Lyrics")
        self.minsize(self.MIN_WIDTH, self.MIN_HEIGHT)
        self.protocol("WM_DELETE_WINDOW", on_hide)
        self.attributes("-topmost", self._settings["topmost"])
        self.attributes("-alpha", self._settings["opacity"])
        self.text = tk.Text(self, wrap="word", relief="flat", borderwidth=0, highlightthickness=0,
                            state="disabled", cursor="arrow", padx=14, pady=10, takefocus=False)
        self.text.pack(fill="both", expand=True)
        self.text.bind("<Button-1>", self._click_line)
        self.text.bind("<ButtonPress-1>", self._start_drag, add="+")
        self.text.bind("<B1-Motion>", self._drag)
        self.text.bind("<ButtonRelease-1>", self._end_drag)
        self.text.bind("<Button-3>", self._popup)
        self.bind("<Button-3>", self._popup)
        self.bind("<Configure>", self._configure_changed)
        self.resize_grip = tk.Label(self, text="◢", cursor="size_nw_se", bg="#2e2e2e", fg="#aaaaaa")
        self.resize_grip.place(relx=1, rely=1, anchor="se")
        self.resize_grip.bind("<ButtonPress-1>", self._start_resize)
        self.resize_grip.bind("<B1-Motion>", self._resize)
        self.resize_grip.bind("<ButtonRelease-1>", self._end_resize)
        self.resize_grip.bind("<Button-3>", self._popup)
        self._menu = self._build_menu()
        self._apply_appearance()
        self._unsubscribe_state = controller.subscribe_state(self._on_state)
        self._unsubscribe_position = controller.subscribe_position(self._on_position)
        self._unsubscribe_updates = lyrics.subscribe_updates(self._on_shared_result)

    def _valid_color(self, value: str) -> bool:
        try:
            self.winfo_rgb(value)
            return True
        except tk.TclError:
            return False

    def _monitors(self):
        return monitor_work_areas() or [self._fallback_monitor()]

    def _fallback_monitor(self):
        from overlay_placement import MonitorWorkArea
        return MonitorWorkArea("PRIMARY", 0, 0, self.winfo_screenwidth(), self.winfo_screenheight(), True)

    @staticmethod
    def _offset_key(track) -> str:
        raw = f"{track.normalized_path}\0{track.file_size}\0{track.mtime_ns}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def apply_lyric_offsets(self, offsets: Mapping[str, float]) -> None:
        self._offsets = dict(offsets)
        state = self.controller.snapshot()
        if state.track is not None:
            self._load_offset(state.track)
            self._active_index = -2
            self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))

    def _load_offset(self, track) -> None:
        self._offset = _number(self._offsets.get(self._offset_key(track)), 0, -5, 5)

    def adjust_offset(self, delta: float) -> None:
        state = self.controller.snapshot()
        if state.track is None:
            return
        self._offset = max(-5, min(5, round(self._offset + delta, 1)))
        key = self._offset_key(state.track)
        if self._offset:
            self._offsets[key] = self._offset
        else:
            self._offsets.pop(key, None)
        self._on_offsets_changed(dict(self._offsets))
        self._active_index = -2
        self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))

    def _on_state(self, state: PlaybackSnapshot) -> None:
        if self._closed:
            return
        track = state.track
        if track is None:
            self._cancel_request()
            self._identity = None
            self._result = None
            self._lines = ()
            self._show_message("Nothing playing")
            return
        identity = (state.track_generation, track.normalized_path, track.file_size, track.mtime_ns)
        if identity != self._identity:
            self._cancel_request()
            self._identity = identity
            self._result = None
            self._lines = ()
            self._active_index = -2
            self._load_offset(track)
            self._show_message("Finding lyrics…")
            if self.state() != "withdrawn":
                serial = self._serial

                def delivered(result: LyricsResult) -> None:
                    if (not self._closed and serial == self._serial and identity == self._identity
                            and state.track_generation == self.controller.snapshot().track_generation):
                        self._request = None
                        self._accept_result(result)

                self._request = self.lyrics.request(track, delivered)

    def _cancel_request(self) -> None:
        self.lyrics.cancel(self._request)
        self._request = None
        self._serial += 1

    def _accept_result(self, result: LyricsResult) -> None:
        self._result = result
        self._lines = result.lines if result.status == "found" else ()
        self._active_index = -2
        self._rendered_lines = ()
        if self._lines:
            state = self.controller.snapshot()
            self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))
        elif result.status == "found":
            self._show_message(result.plain_text or "No lyrics found")
        elif result.status == "instrumental":
            self._show_message("Instrumental track")
        elif result.status == "rate_limited":
            self._show_message("Lyrics service temporarily unavailable")
        elif result.status == "error":
            self._show_message("Could not load lyrics")
        else:
            self._show_message("No lyrics found")

    def _on_shared_result(self, track, result: LyricsResult) -> None:
        state = self.controller.snapshot()
        if (not self._closed and state.track is not None and self._identity is not None
                and track.normalized_path == state.track.normalized_path
                and track.file_size == state.track.file_size and track.mtime_ns == state.track.mtime_ns):
            self._accept_result(result)

    def _on_position(self, update: PositionUpdate) -> None:
        if self._closed or not self._lines or update.track_generation != self.controller.snapshot().track_generation:
            return
        index = active_line_index(self._lines, update.position_s + self._offset)
        if index == self._active_index:
            return
        self._active_index = index
        mode = self.appearance["mode"]
        if mode == "Scrolling":
            self._render_scrolling()
        else:
            self._render_focused()

    def _set_text(self, content: str) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", content)
        self.text.tag_add("align", "1.0", "end")
        self.text.configure(state="disabled")

    def _show_message(self, content: str) -> None:
        self._rendered_lines = ()
        self._set_text(content)
        self.text.tag_remove("active", "1.0", "end")

    def _render_focused(self) -> None:
        index = self._active_index
        neighbor = bool(self.appearance["show_neighbor"])
        if self.appearance["mode"] == "Karaoke":
            indexes = [index, index + 1] if neighbor else [index]
        else:
            indexes = [index - 1, index, index + 1] if neighbor else [index]
        lines = tuple(self._lines[i] for i in indexes if 0 <= i < len(self._lines))
        if lines == self._rendered_lines and self._rendered_mode == self.appearance["mode"]:
            return
        self._rendered_lines, self._rendered_mode = lines, self.appearance["mode"]
        self._set_text("\n".join(line.text for line in lines))
        self.text.tag_remove("active", "1.0", "end")
        for row, line in enumerate(lines, 1):
            self.text.tag_add("inactive", f"{row}.0", f"{row}.end")
            if 0 <= index < len(self._lines) and line is self._lines[index]:
                self.text.tag_add("active", f"{row}.0", f"{row}.end")

    def _render_scrolling(self) -> None:
        if self._rendered_lines != self._lines or self._rendered_mode != "Scrolling":
            self._set_text("\n".join(line.text for line in self._lines))
            self.text.tag_add("inactive", "1.0", "end")
            self._rendered_lines = self._lines
            self._rendered_mode = "Scrolling"
        self.text.tag_remove("active", "1.0", "end")
        index = self._active_index
        if index >= 0:
            self.text.tag_add("active", f"{index + 1}.0", f"{index + 1}.end")
            self._scroll_to_active(index)

    def _scroll_to_active(self, index: int) -> None:
        if self._scroll_job is not None:
            self.after_cancel(self._scroll_job)
        target = max(0, index - int(self.appearance["visible_lines"]) // 2)

        def step(remaining: int = 12) -> None:
            self._scroll_job = None
            if self._closed or self.state() == "withdrawn":
                return
            current = int(self.text.index("@0,0").split(".")[0]) - 1
            difference = target - current
            if difference and remaining > 0:
                self.text.yview_scroll(max(-3, min(3, difference)), "units")
                self._scroll_job = self.after(25, step, remaining - 1)

        step()

    def _click_line(self, event: tk.Event) -> str | None:
        if self._settings["locked"] or not self._rendered_lines:
            return None
        row = int(self.text.index(f"@{event.x},{event.y}").split(".")[0]) - 1
        if 0 <= row < len(self._rendered_lines):
            self.controller.seek(self._rendered_lines[row].time_s)
            return "break"
        return None

    def _apply_appearance(self) -> None:
        a = self.appearance
        background = str(a["background_color"])
        # Tk's window alpha applies to all children. Blend the text pane with the
        # dark host color for an independent background-opacity appearance control.
        rgb = self.winfo_rgb(background)
        base = self.winfo_rgb("#2e2e2e")
        amount = float(a["background_opacity"])
        blended = "#" + "".join(f"{round((base[i] * (1 - amount) + rgb[i] * amount) / 257):02x}" for i in range(3))
        self.configure(bg=blended)
        self.text.configure(bg=blended, fg=a["text_color"], insertbackground=a["text_color"],
                            font=(a["font_family"], a["font_size"]), spacing1=a["line_spacing"],
                            spacing3=a["line_spacing"])
        self.text.tag_configure("active", foreground=a["active_color"])
        self.text.tag_configure("inactive", foreground=a["inactive_color"])
        self.text.tag_configure("align", justify=a["alignment"])
        self.text.tag_add("align", "1.0", "end")
        self.resize_grip.configure(bg=blended)
        self.overrideredirect(a["mode"] == "Karaoke")
        self._rendered_mode = None
        if self._lines:
            if a["mode"] == "Scrolling":
                self._render_scrolling()
            else:
                self._render_focused()

    def _persist_appearance(self) -> None:
        self.manager.update_settings(self.widget_id, {"settings": self.appearance})
        self._apply_appearance()

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            return
        self.appearance["mode"] = mode
        self._persist_appearance()

    def _choose_color(self, key: str) -> None:
        color = colorchooser.askcolor(color=str(self.appearance[key]), parent=self)[1]
        if color:
            self.appearance[key] = color
            self._persist_appearance()

    def _ask_text(self, key: str, label: str) -> None:
        value = simpledialog.askstring(label, label, initialvalue=str(self.appearance[key]), parent=self)
        if value is not None:
            self.appearance[key] = value
            self.appearance = validate_appearance(self.appearance, self._valid_color)
            self._persist_appearance()

    def _ask_number(self, key: str, label: str, low: int, high: int) -> None:
        value = simpledialog.askinteger(label, label, initialvalue=int(self.appearance[key]),
                                        minvalue=low, maxvalue=high, parent=self)
        if value is not None:
            self.appearance[key] = value
            self._persist_appearance()

    def _build_menu(self) -> tk.Menu:
        menu = tk.Menu(self, tearoff=False, bg="#2e2e2e", fg="#ffffff")
        modes = tk.Menu(menu, tearoff=False)
        for mode in MODES:
            modes.add_command(label=mode, command=lambda selected=mode: self.set_mode(selected))
        menu.add_cascade(label="Display mode", menu=modes)
        menu.add_command(label="Font family…", command=lambda: self._ask_text("font_family", "Font family"))
        menu.add_command(label="Font size…", command=lambda: self._ask_number("font_size", "Font size", 8, 48))
        for label, key in (("Text color", "text_color"), ("Active line color", "active_color"),
                           ("Inactive line color", "inactive_color"), ("Background color", "background_color")):
            menu.add_command(label=label + "…", command=lambda selected=key: self._choose_color(selected))
        menu.add_command(label="Background opacity…", command=self._ask_background_opacity)
        menu.add_command(label="Widget opacity…", command=self._ask_opacity)
        align = tk.Menu(menu, tearoff=False)
        for value in ("left", "center", "right"):
            align.add_command(label=value.title(), command=lambda selected=value: self._set_option("alignment", selected))
        menu.add_cascade(label="Alignment", menu=align)
        menu.add_command(label="Visible lines…", command=lambda: self._ask_number("visible_lines", "Visible lines", 2, 15))
        menu.add_command(label="Line spacing…", command=lambda: self._ask_number("line_spacing", "Line spacing", 0, 30))
        menu.add_command(label="Show neighboring line", command=lambda: self._set_option("show_neighbor", not self.appearance["show_neighbor"]))
        menu.add_separator()
        menu.add_command(label="Search again", command=self.search_again)
        menu.add_command(label="Choose lyrics match…", command=self.choose_match)
        menu.add_command(label="Lyrics earlier −0.5 s", command=lambda: self.adjust_offset(-.5))
        menu.add_command(label="Lyrics later +0.5 s", command=lambda: self.adjust_offset(.5))
        menu.add_command(label="Reset lyrics offset", command=lambda: self.adjust_offset(-self._offset))
        menu.add_separator()
        menu.add_command(label="Always on top", command=lambda: self.set_topmost(not self._settings["topmost"]))
        menu.add_command(label="Lock position", command=lambda: self.set_locked(not self._settings["locked"]))
        menu.add_command(label="Restore defaults", command=self.restore_defaults)
        menu.add_command(label="Hide desktop lyrics", command=self._on_hide)
        return menu

    def _popup(self, event: tk.Event) -> None:
        self._menu.tk_popup(event.x_root, event.y_root)
        self._menu.grab_release()

    def _set_option(self, key: str, value: object) -> None:
        self.appearance[key] = value
        self._persist_appearance()

    def _ask_background_opacity(self) -> None:
        value = simpledialog.askfloat("Background opacity", "Background opacity (0–100%)",
                                      initialvalue=round(float(self.appearance["background_opacity"]) * 100),
                                      minvalue=0, maxvalue=100, parent=self)
        if value is not None:
            self._set_option("background_opacity", value / 100)

    def _ask_opacity(self) -> None:
        value = simpledialog.askfloat("Widget opacity", "Widget opacity (60–100%)",
                                      initialvalue=round(self._settings["opacity"] * 100),
                                      minvalue=60, maxvalue=100, parent=self)
        if value is not None:
            self._settings["opacity"] = value / 100
            self.attributes("-alpha", value / 100)
            self.manager.update_settings(self.widget_id, {"opacity": value / 100})

    def set_topmost(self, value: bool) -> None:
        self._settings["topmost"] = bool(value)
        self.attributes("-topmost", bool(value))
        self.manager.update_settings(self.widget_id, {"topmost": bool(value)})

    def set_locked(self, value: bool) -> None:
        self._settings["locked"] = bool(value)
        self.manager.update_settings(self.widget_id, {"locked": bool(value)})

    def restore_defaults(self) -> None:
        self.appearance = dict(DEFAULT_APPEARANCE)
        self._persist_appearance()

    def search_again(self) -> None:
        state = self.controller.snapshot()
        if state.track is None:
            return
        identity, serial = self._identity, self._serial

        def received(result: LyricsResult) -> None:
            if identity == self._identity and serial == self._serial and result.status == "found":
                self._accept_result(result)

        self.lyrics.search_again(state.track, received)

    def choose_match(self) -> None:
        state = self.controller.snapshot()
        if state.track is None:
            return
        identity, serial = self._identity, self._serial

        def found(candidates: tuple[dict, ...]) -> None:
            if self._closed or identity != self._identity or serial != self._serial:
                return
            dialog = tk.Toplevel(self)
            dialog.title("Choose Lyrics Match")
            choices = tk.Listbox(dialog, width=62, height=min(10, max(2, len(candidates))))
            choices.pack(fill="both", expand=True, padx=8, pady=8)
            for item in candidates:
                choices.insert("end", f"{item.get('trackName', '')} — {item.get('artistName', '')}"
                              f"  [{'Timed' if item.get('syncedLyrics') else 'Plain'}]")
            if candidates:
                choices.selection_set(0)
            else:
                choices.insert("end", "No matching lyrics found")

            def select(_event=None) -> None:
                selection = choices.curselection()
                if not selection or selection[0] >= len(candidates):
                    return
                candidate = candidates[selection[0]]
                dialog.destroy()
                if identity == self._identity and serial == self._serial:
                    self.lyrics.select_candidate(state.track, candidate,
                                                 lambda result: self._accept_result(result) if
                                                 not self._closed and identity == self._identity and serial == self._serial
                                                 and result.status == "found" else None)

            tk.Button(dialog, text="Use Match", command=select).pack(pady=(0, 8))
            choices.bind("<Double-Button-1>", select)

        self.lyrics.search_candidates(state.track, found)

    def _start_drag(self, event: tk.Event) -> None:
        if not self._settings["locked"]:
            self._drag_origin = (event.x_root, event.y_root, self.winfo_x(), self.winfo_y())

    def _drag(self, event: tk.Event) -> None:
        if self._drag_origin and not self._settings["locked"] and self.appearance["mode"] == "Karaoke":
            x, y, left, top = self._drag_origin
            self.geometry(f"+{left + event.x_root - x}+{top + event.y_root - y}")

    def _end_drag(self, _event: tk.Event) -> None:
        if self._drag_origin:
            self._drag_origin = None
            self._schedule_save()

    def _start_resize(self, event: tk.Event) -> None:
        if not self._settings["locked"]:
            self._resize_origin = (event.x_root, event.y_root, self.winfo_width(), self.winfo_height())

    def _resize(self, event: tk.Event) -> None:
        if self._resize_origin and not self._settings["locked"]:
            x, y, width, height = self._resize_origin
            self.geometry(f"{max(self.MIN_WIDTH, width + event.x_root - x)}x{max(self.MIN_HEIGHT, height + event.y_root - y)}")

    def _end_resize(self, _event: tk.Event) -> None:
        if self._resize_origin:
            self._resize_origin = None
            self._schedule_save()

    def _configure_changed(self, event: tk.Event) -> None:
        if event.widget is self and self._placed and not self._closed and self.state() != "withdrawn":
            self._schedule_save()

    def _schedule_save(self) -> None:
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(350, self._persist_geometry)

    def _persist_geometry(self) -> None:
        self._save_job = None
        if self._closed or not self._placed:
            return
        rect = Rect(self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        monitor = monitor_for_rect(rect, self._monitors())
        clamped = clamp_rect(rect, monitor)
        if clamped != rect:
            self.geometry(f"{clamped.width}x{clamped.height}+{clamped.x}+{clamped.y}")
        self.manager.update_settings(self.widget_id, {"placement": save_layout(clamped, monitor, scale=self._settings["scale"])})

    def show(self) -> None:
        if self._closed:
            return
        if not self._placed:
            placement = self._settings["placement"]
            width = max(self.MIN_WIDTH, min(1200, placement.get("width") or 460))
            height = max(self.MIN_HEIGHT, min(800, placement.get("height") or 170))
            rect = restore_rect(placement, self._monitors(), width=width, height=height)
            self.geometry(f"{rect.width}x{rect.height}+{rect.x}+{rect.y}")
            self._placed = True
        self.deiconify()
        self.attributes("-topmost", self._settings["topmost"])
        self._on_state(self.controller.snapshot())

    def hide(self) -> None:
        if self._closed:
            return
        if self._save_job:
            self.after_cancel(self._save_job)
            self._save_job = None
        if self._scroll_job:
            self.after_cancel(self._scroll_job)
            self._scroll_job = None
        self._persist_geometry()
        self.withdraw()
        self._cancel_request()
        self._identity = None

    def close(self) -> None:
        if self._closed:
            return
        self.hide()
        self._closed = True
        self._unsubscribe_state()
        self._unsubscribe_position()
        self._unsubscribe_updates()
        self.destroy()
