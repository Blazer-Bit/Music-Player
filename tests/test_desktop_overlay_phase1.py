import ctypes
import io
import json
import gc
import os
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import offline_music_player_fixed as player_module
from overlay_resources import ArtworkService
from playback_controller import TrackInfo
from playback_controller import PositionUpdate
from waveform_service import WaveformService
from lyrics_service import LyricsService


@unittest.skipUnless(sys.platform == "win32", "Phase 1 window checks use Windows Tk")
class DesktopOverlayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config = Path(self.temp.name) / "config.json"
        self.environment = patch.dict(os.environ, {"SDL_AUDIODRIVER": "dummy"})
        self.config = patch.object(player_module, "CONFIG_PATH", config)
        self.legacy = patch.object(player_module, "LEGACY_CONFIG_PATH", Path(self.temp.name) / "legacy.json")
        for item in (self.environment, self.config, self.legacy):
            item.start()
            self.addCleanup(item.stop)
        self.app = player_module.MusicPlayer()
        self.addCleanup(self._close_app)
        self.audio_paths = []
        for name in ("a", "b"):
            path = Path(self.temp.name) / f"{name}.wav"
            with wave.open(str(path), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(8000)
                audio.writeframes(b"\x00\x00" * 16000)
            self.audio_paths.append(path)

    def _close_app(self):
        app = self.app
        app._on_close()
        self.app = None
        del app
        gc.collect()

    def test_show_hide_reuses_one_overlay_window(self):
        self.app._set_overlay_visible(True)
        first = self.app.overlay
        self.app.update()
        self.assertEqual(first.state(), "normal")
        self.app._set_overlay_visible(False)
        self.assertEqual(first.state(), "withdrawn")
        self.app._set_overlay_visible(True)
        self.app.update()
        self.assertIs(self.app.overlay, first)
        self.assertEqual(first.state(), "normal")

    def test_overlay_visibility_is_saved_in_config(self):
        self.app._set_overlay_visible(True)
        self.app._save_config()
        config = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertTrue(config["overlay_visible"])
        self.app._set_overlay_visible(False)
        self.app._save_config()
        config = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertFalse(config["overlay_visible"])

    def test_drag_moves_the_whole_unlocked_overlay(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        self.app.update()
        original = (overlay.winfo_x(), overlay.winfo_y())

        overlay.container.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        self.app.update()
        overlay.container.event_generate("<B1-Motion>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()
        overlay.container.event_generate("<ButtonRelease-1>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()

        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), (original[0] - 60, original[1] - 30))

    def test_lock_prevents_whole_widget_drag(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        self.app.update()
        overlay.set_locked(True)
        original = (overlay.winfo_x(), overlay.winfo_y())

        overlay.container.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        overlay.container.event_generate("<B1-Motion>", x=90, y=50, rootx=180, rooty=140)
        overlay.container.event_generate("<ButtonRelease-1>", x=90, y=50, rootx=180, rooty=140)
        self.app.update()

        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), original)

    def test_overlay_layout_preferences_are_persisted(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_scale(1.25)
        overlay.set_topmost(False)
        overlay.set_locked(True)
        self.app._save_config()

        config = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        layout = config["overlay_layout"]
        self.assertEqual(layout["version"], 1)
        self.assertEqual(layout["scale"], 1.25)
        self.assertFalse(layout["topmost"])
        self.assertTrue(layout["locked"])
        self.assertEqual(overlay.winfo_width(), 415)

    def test_hover_controls_follow_and_control_shared_playback(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        self.app.controller.replace_queue([
            TrackInfo(self.audio_paths[0], 2, "First", "Artist A"),
            TrackInfo(self.audio_paths[1], 2, "Second", "Artist B"),
        ])
        self.app.update()
        overlay.container.event_generate("<Enter>")
        self.app.update()
        self.assertTrue(overlay.controls.winfo_ismapped())
        overlay.play_pause_button.invoke()
        self.assertEqual(self.app.controller.snapshot().status, "playing")
        self.assertEqual(overlay.play_pause_button.cget("text"), "⏸")
        overlay.next_button.invoke()
        self.assertEqual(self.app.controller.snapshot().current_index, 1)
        overlay.previous_button.invoke()
        self.assertEqual(self.app.controller.snapshot().current_index, 0)
        overlay.play_pause_button.invoke()
        self.assertEqual(self.app.controller.snapshot().status, "paused")
        overlay.container.event_generate("<Leave>", x=-1, y=-1)
        self.app.update()
        self.assertFalse(overlay.controls.winfo_ismapped())

    def test_open_main_player_restores_and_focuses_main_window(self):
        self.app._set_overlay_visible(True)
        self.app.update()
        self.app.iconify()
        self.app.update()

        self.app.overlay.open_main_player()
        self.app.update()

        self.assertEqual(self.app.state(), "normal")
        self.assertEqual(self.app.focus_get(), self.app)

    def test_opacity_is_applied_and_saved_with_overlay_layout(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_opacity(0.8)
        self.app._save_config()

        config = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertAlmostEqual(float(overlay.attributes("-alpha")), 0.8, places=2)
        self.assertEqual(config["overlay_layout"]["opacity"], 0.8)

    def test_waveform_module_can_be_toggled_and_remembers_visibility(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        original_height = overlay.winfo_height()

        overlay.set_waveform_visible(True)
        self.app.update()
        self.assertGreater(overlay.winfo_height(), original_height)
        self.app._save_config()
        config = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertTrue(config["overlay_layout"]["waveform_visible"])

        overlay.set_waveform_visible(False)
        self.app.update()
        self.assertEqual(overlay.winfo_height(), original_height)

    def test_dragging_waveform_moves_the_whole_overlay(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        self.app.update()
        original = (overlay.winfo_x(), overlay.winfo_y())

        overlay.waveform_canvas.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        self.app.update()
        overlay.waveform_canvas.event_generate("<B1-Motion>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()
        overlay.waveform_canvas.event_generate("<ButtonRelease-1>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()

        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), (original[0] - 60, original[1] - 30))

    def test_waveform_follows_active_track_and_position_without_rebuilding_bars(self):
        self.app.waveforms.close()
        self.app.waveforms = WaveformService(
            cache_dir=Path(self.temp.name) / "waveform_cache",
            decoder=lambda _path, bins: tuple(0.5 for _ in range(bins)),
        )
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist A")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 4
        while len(overlay.waveform_bars) == 0 and time.monotonic() < deadline:
            self.app.update()
            time.sleep(0.01)
        self.assertTrue(overlay.waveform_bars)
        bars = tuple(overlay.waveform_bars)
        overlay._on_position(PositionUpdate(self.app.controller.snapshot().track_generation, 0.0, 2.0))
        self.assertEqual(overlay.waveform_canvas.itemcget(bars[0], "fill"), "#777777")

        overlay._on_position(PositionUpdate(self.app.controller.snapshot().track_generation, 1.0, 2.0))
        self.assertEqual(tuple(overlay.waveform_bars), bars)
        self.assertEqual(overlay.waveform_canvas.itemcget(bars[0], "fill"), "#65c8ff")
        self.assertEqual(overlay.waveform_canvas.itemcget(bars[-1], "fill"), "#777777")

    def test_lyrics_toggle_changes_height_and_persists(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        original_height = overlay.winfo_height()
        overlay.set_lyrics_visible(True)
        self.app.update()
        self.assertGreater(overlay.winfo_height(), original_height)
        self.app._save_config()
        config = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertTrue(config["overlay_layout"]["lyrics_visible"])
        overlay.set_lyrics_visible(False)
        self.app.update()
        self.assertEqual(overlay.winfo_height(), original_height)

    def test_synchronized_lyrics_follow_position_seek_and_clear_on_skip(self):
        self.audio_paths[0].with_suffix(".lrc").write_text(
            "[00:00.00] First\n[00:01.00] Second\n[00:01.50] Third", encoding="utf-8")
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([
            TrackInfo(self.audio_paths[0], 2, "First", "Artist A"),
            TrackInfo(self.audio_paths[1], 2, "Second", "Artist B"),
        ])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while "First" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("Third", overlay.lyrics_text.get("1.0", "end"))
        generation = self.app.controller.snapshot().track_generation
        overlay._on_position(PositionUpdate(generation, 1.2, 2))
        self.assertEqual(tuple(map(str, overlay.lyrics_text.tag_ranges("current_lyric"))),
                         ("2.0", "2.6"))
        self.app.controller.toggle_pause()
        self.assertEqual(tuple(map(str, overlay.lyrics_text.tag_ranges("current_lyric"))),
                         ("2.0", "2.6"))
        overlay._on_position(PositionUpdate(generation, 0.2, 2))
        self.assertEqual(tuple(map(str, overlay.lyrics_text.tag_ranges("current_lyric"))),
                         ("1.0", "1.5"))
        self.app.controller.next()
        self.assertNotIn("First", overlay.lyrics_text.get("1.0", "end"))
        self.assertEqual(overlay.lyrics_text.get("1.0", "end").strip(), "Loading lyrics…")

    def test_plain_lyrics_and_search_again_use_online_result(self):
        self.audio_paths[0].with_suffix(".txt").write_text("Local words\nSecond line", encoding="utf-8")
        self.app.lyrics.close()
        self.app.lyrics = LyricsService(cache_dir=Path(self.temp.name) / "lyrics_cache",
                                        embedded_reader=lambda _: None,
                                        provider=lambda _: {"plainLyrics": "Online words", "id": 17})
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist A")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while "Local words" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("Second line", overlay.lyrics_text.get("1.0", "end"))
        overlay.search_again_lyrics()
        deadline = time.monotonic() + 3
        while "Online words" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("Online words", overlay.lyrics_text.get("1.0", "end"))

    def test_skipped_tracks_ignore_late_lyrics_and_hidden_overlay_cancels_work(self):
        release = threading.Event()
        started = threading.Event()

        def provider(track):
            if track.path == self.audio_paths[0]:
                started.set()
                release.wait(2)
                return {"plainLyrics": "Old song words"}
            return {"plainLyrics": "New song words"}

        self.app.lyrics.close()
        self.app.lyrics = LyricsService(cache_dir=Path(self.temp.name) / "lyrics_cache",
                                        embedded_reader=lambda _: None, provider=provider)
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([
            TrackInfo(self.audio_paths[0], 2, "First", "Artist A"),
            TrackInfo(self.audio_paths[1], 2, "Second", "Artist B"),
        ])
        self.assertTrue(self.app.controller.play(0))
        self.assertTrue(started.wait(2))
        self.app.controller.next()
        self.assertEqual(overlay.lyrics_text.get("1.0", "end").strip(), "Loading lyrics…")
        release.set()
        deadline = time.monotonic() + 3
        while "New song words" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("New song words", overlay.lyrics_text.get("1.0", "end"))
        self.assertNotIn("Old song words", overlay.lyrics_text.get("1.0", "end"))
        self.app._set_overlay_visible(False)
        self.assertEqual(overlay.lyrics_text.get("1.0", "end").strip(), "")

    def test_lyrics_panel_scrolls_to_the_highlighted_line_after_seek(self):
        sidecar = self.audio_paths[0].with_suffix(".lrc")
        sidecar.write_text("\n".join(f"[00:{index:02d}.00] Line {index}" for index in range(30)),
                           encoding="utf-8")
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 30, "First", "Artist A")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while "Line 29" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        generation = self.app.controller.snapshot().track_generation
        overlay._on_position(PositionUpdate(generation, 25, 30))
        self.app.update_idletasks()
        self.assertIsNotNone(overlay.lyrics_text.bbox("26.0"))
        overlay._on_position(PositionUpdate(generation, 2, 30))
        self.app.update_idletasks()
        self.assertIsNotNone(overlay.lyrics_text.bbox("3.0"))

    def test_dragging_lyrics_panel_moves_the_whole_overlay(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.update()
        original = (overlay.winfo_x(), overlay.winfo_y())
        overlay.lyrics_text.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        self.app.update()
        overlay.lyrics_text.event_generate("<B1-Motion>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()
        overlay.lyrics_text.event_generate("<ButtonRelease-1>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()
        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), (original[0] - 60, original[1] - 30))

    def test_overlay_shows_only_active_track_and_follows_pause_and_skip(self):
        self.app._set_overlay_visible(True)
        self.app.controller.replace_queue([
            TrackInfo(self.audio_paths[0], 2, "First", "Artist A"),
            TrackInfo(self.audio_paths[1], 2, "Second", "Artist B"),
        ])
        self.app.update()
        self.assertEqual(self.app.overlay.title_var.get(), "Nothing playing")
        self.app.controller.play(0)
        self.app.update()
        self.assertEqual((self.app.overlay.title_var.get(), self.app.overlay.artist_var.get()), ("First", "Artist A"))
        self.app.controller.toggle_pause()
        self.app.update()
        self.assertEqual(self.app.overlay.title_var.get(), "First")
        self.app.controller.next()
        self.app.update()
        self.assertEqual((self.app.overlay.title_var.get(), self.app.overlay.artist_var.get()), ("Second", "Artist B"))
        self.app.controller.stop()
        self.app.update()
        self.assertEqual(self.app.overlay.title_var.get(), "Nothing playing")

    def test_overlay_stays_visible_when_root_is_minimized(self):
        self.app._set_overlay_visible(True)
        self.app.update()
        self.app.iconify()
        self.app.update()
        self.assertEqual(self.app.state(), "iconic")
        self.assertEqual(self.app.overlay.state(), "normal")
        native_handle = ctypes.windll.user32.GetAncestor(self.app.overlay.winfo_id(), 2)
        self.assertTrue(ctypes.windll.user32.IsWindowVisible(native_handle))
        self.assertFalse(ctypes.windll.user32.IsIconic(native_handle))
        self.app.deiconify()

    def test_main_and_overlay_receive_shared_prepared_art(self):
        output = io.BytesIO()
        Image.new("RGB", (400, 200), "red").save(output, "PNG")
        prepared_source = output.getvalue()
        self.app.artwork.close()
        self.app.artwork = ArtworkService(extract=lambda path: prepared_source)
        self.app._set_overlay_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist A")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while (self.app.album_art is None or self.app.overlay._photo is None) and time.monotonic() < deadline:
            self.app.update()
            time.sleep(0.01)
        self.assertIsNotNone(self.app.album_art)
        self.assertIsNotNone(self.app.overlay._photo)
        self.assertIsNot(self.app.album_art, self.app.overlay._photo)


if __name__ == "__main__":
    unittest.main()
