"""Compact Now Playing view; playback and artwork remain shared services."""

from __future__ import annotations

import base64
import tkinter as tk
from typing import Callable

from playback_controller import PlaybackController, PlaybackSnapshot
from overlay_resources import ArtworkService


class DesktopOverlay(tk.Toplevel):
    WIDTH = 332
    HEIGHT = 96
    ART_SIZE = 72

    def __init__(
        self,
        root: tk.Tk,
        controller: PlaybackController,
        artwork: ArtworkService,
        on_hide: Callable[[], None],
    ) -> None:
        super().__init__(root)
        self.withdraw()
        self.overrideredirect(True)
        self.configure(bg="#2e2e2e")
        self.geometry(f"{self.WIDTH}x{self.HEIGHT}+0+0")
        self.protocol("WM_DELETE_WINDOW", on_hide)
        self._controller = controller
        self._artwork = artwork
        self._art_request: int | None = None
        self._art_identity: tuple[object, ...] | None = None
        self._photo: tk.PhotoImage | None = None
        self._closed = False

        container = tk.Frame(self, bg="#2e2e2e", highlightbackground="#555555", highlightthickness=1)
        container.pack(fill="both", expand=True)
        self.art_label = tk.Label(
            container, width=self.ART_SIZE, height=self.ART_SIZE,
            bg="#202020", fg="#cfcfcf", text="No art", font=("Segoe UI", 8),
        )
        self.art_label.place(x=12, y=12, width=self.ART_SIZE, height=self.ART_SIZE)
        self.title_var = tk.StringVar(value="Nothing playing")
        self.artist_var = tk.StringVar(value="")
        tk.Label(
            container, textvariable=self.title_var, bg="#2e2e2e", fg="#ffffff",
            anchor="w", font=("Segoe UI", 11, "bold"),
        ).place(x=98, y=24, width=220, height=26)
        tk.Label(
            container, textvariable=self.artist_var, bg="#2e2e2e", fg="#cfcfcf",
            anchor="w", font=("Segoe UI", 9),
        ).place(x=98, y=52, width=220, height=21)
        self._unsubscribe = controller.subscribe_state(self._on_state)

    @staticmethod
    def _shorten(value: str, limit: int = 29) -> str:
        return value if len(value) <= limit else value[: limit - 1] + "…"

    def _on_state(self, state: PlaybackSnapshot) -> None:
        if self._closed:
            return
        track = state.track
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
        identity = (state.track_generation, track.normalized_path, track.file_size, track.mtime_ns)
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

        self._art_request = self._artwork.request(
            track.path, track.file_size, track.mtime_ns, self.ART_SIZE, delivered,
        )

    def show(self) -> None:
        if self._closed:
            return
        if self.state() == "withdrawn":
            self.update_idletasks()
            x = max(0, self.winfo_screenwidth() - self.WIDTH - 24)
            y = max(0, self.winfo_screenheight() - self.HEIGHT - 72)
            self.geometry(f"{self.WIDTH}x{self.HEIGHT}+{x}+{y}")
            self.deiconify()
        self._on_state(self._controller.snapshot())

    def hide(self) -> None:
        if self._closed:
            return
        self.withdraw()
        self._clear_art()

    def close(self) -> None:
        if self._closed:
            return
        self._unsubscribe()
        self.hide()
        self._closed = True
        self.destroy()
