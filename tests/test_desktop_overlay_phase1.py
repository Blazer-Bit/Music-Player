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
from lyrics_service import LyricsResult, LyricsService
from tk_test_support import close_player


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
                audio.writeframes(b"\x00\x00" * 80000)
            self.audio_paths.append(path)

    def _close_app(self):
        app = self.app
        close_player(app)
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

    def test_legacy_layout_restores_through_manager_and_round_trips(self):
        close_player(self.app)
        layout = {"version": 1, "monitor": "MISSING", "x_ratio": .3, "y_ratio": .4,
                  "scale": 1.25, "opacity": .8, "topmost": False, "locked": True,
                  "collapsed": True, "waveform_visible": True, "lyrics_visible": True,
                  "header_order": ["metadata", "art"], "lower_order": ["lyrics", "waveform"],
                  "future_option": {"keep": 1}}
        player_module.CONFIG_PATH.write_text(json.dumps({"overlay_layout": layout,
                                                        "overlay_visible": True, "unknown_root": 7}), encoding="utf-8")
        self.app = player_module.MusicPlayer()
        self.app.update()
        overlay = self.app.overlay
        self.assertIs(self.app.widget_manager.get_widget("desktop_overlay"), overlay)
        self.assertEqual(overlay.presentation_mode, "Full")
        for key in ("scale", "opacity", "topmost", "locked", "collapsed", "header_order", "lower_order"):
            self.assertEqual(overlay.layout_settings[key], layout[key])
        self.assertEqual(overlay.winfo_width(), 415)
        from overlay_placement import restore_rect
        expected = restore_rect(layout, overlay._monitors(), width=415, height=120)
        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), (expected.x, expected.y))
        self.app._save_config()
        saved = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["unknown_root"], 7)
        self.assertEqual(saved["overlay_layout"]["future_option"], {"keep": 1})
        self.assertTrue(saved["widgets"]["instances"]["desktop_overlay"]["visible"])
        close_player(self.app)
        self.app = player_module.MusicPlayer()
        self.app.update()
        self.assertEqual(self.app.overlay.presentation_mode, "Full")
        self.assertTrue(self.app.widget_manager.get_settings("desktop_overlay")["locked"])

    def test_application_shutdown_cleans_other_registered_widgets(self):
        from unittest.mock import Mock
        other = Mock()
        self.app.widget_manager.register("other", other, "test")
        close_player(self.app)
        other.close.assert_called_once_with()

    def test_malformed_widget_config_does_not_prevent_startup(self):
        close_player(self.app)
        player_module.CONFIG_PATH.write_text(json.dumps({"overlay_visible": True,
            "widgets": {"instances": {"desktop_overlay": {"scale": "invalid", "opacity": [],
                "placement": "bad", "settings": {"header_order": 42, "collapsed": []}}}}}), encoding="utf-8")
        self.app = player_module.MusicPlayer()
        self.app.update()
        self.assertIsNotNone(self.app.overlay)
        self.assertEqual(self.app.overlay.layout_settings["scale"], 1.0)
        self.assertFalse(self.app.overlay.layout_settings["collapsed"])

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

    def test_dragging_waveform_does_not_move_the_overlay(self):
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

        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), original)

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
        self.app.controller.toggle_pause()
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

    def test_waveform_seek_uses_plot_bounds_and_commits_on_release(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        self.app.controller.toggle_pause()
        self.app.update()
        left, right, width = overlay._waveform_plot_geometry()
        self.assertGreater(left, 0)
        self.assertEqual(overlay._waveform_time_at(left - 50, 2), 0)
        self.assertEqual(overlay._waveform_time_at(right + 50, 2), 2)
        overlay.set_scale(1.25)
        left, right, width = overlay._waveform_plot_geometry()
        self.assertAlmostEqual(overlay._waveform_time_at(left + width / 4, 2), .5)
        overlay.waveform_canvas.event_generate("<ButtonPress-1>", x=left, y=12)
        overlay.waveform_canvas.event_generate("<B1-Motion>", x=right, y=12)
        self.assertEqual(self.app.controller.snapshot().position_s, 0)
        overlay.waveform_canvas.event_generate("<ButtonRelease-1>", x=left + width // 2, y=12)
        self.assertAlmostEqual(self.app.controller.snapshot().position_s, 1, delta=.05)

    def test_waveform_drag_makes_one_seek_and_failed_seek_restores_time(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        self.app.controller.toggle_pause()
        self.app.update()
        left, right, _ = overlay._waveform_plot_geometry()
        with patch.object(self.app.controller, "seek", wraps=self.app.controller.seek) as seek:
            overlay.waveform_canvas.event_generate("<ButtonPress-1>", x=left, y=12)
            overlay.waveform_canvas.event_generate("<B1-Motion>", x=right, y=12)
            overlay.waveform_canvas.event_generate("<B1-Motion>", x=right - 20, y=12)
            self.assertEqual(seek.call_count, 0)
            overlay.waveform_canvas.event_generate("<ButtonRelease-1>", x=right, y=12)
            self.assertEqual(seek.call_count, 1)
        confirmed = self.app.controller.snapshot().position_s
        with patch.object(self.app.controller.backend, "seek", side_effect=RuntimeError("seek failed")), \
             patch.object(player_module.messagebox, "showerror"):
            overlay.waveform_canvas.event_generate("<ButtonPress-1>", x=left, y=12)
            overlay.waveform_canvas.event_generate("<ButtonRelease-1>", x=left, y=12)
        self.assertEqual(self.app.controller.snapshot().position_s, confirmed)
        self.assertTrue(overlay.time_var.get().startswith("0:02 /"))

    def test_unavailable_waveform_keeps_seekable_progress_line(self):
        self.app.waveforms.close()
        def fail_decode(_path, _bins):
            raise RuntimeError("decode unavailable")
        self.app.waveforms = WaveformService(cache_dir=Path(self.temp.name) / "waveform_cache",
                                             decoder=fail_decode)
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while overlay._waveform_request is not None and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIsNotNone(overlay._fallback_progress_item)
        overlay._on_position(PositionUpdate(self.app.controller.snapshot().track_generation, 1, 2))
        coords = overlay.waveform_canvas.coords(overlay._fallback_progress_item)
        self.assertGreater(coords[2], coords[0])

    def test_waveform_hover_reuses_one_canvas_label(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        self.app.update()
        left, right, _ = overlay._waveform_plot_geometry()
        overlay.waveform_canvas.event_generate("<Motion>", x=left, y=14)
        label = overlay._hover_item
        self.assertIsNotNone(label)
        overlay.waveform_canvas.event_generate("<Motion>", x=right, y=14)
        self.assertEqual(overlay._hover_item, label)
        self.assertEqual(overlay.waveform_canvas.itemcget(label, "text"), "0:02")

    def test_waveform_plot_and_fallback_realign_immediately_after_scale(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while not overlay.waveform_bars and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertTrue(overlay.waveform_bars)
        overlay.set_scale(1.5)
        left, right, width = overlay._waveform_plot_geometry()
        last_x = overlay.waveform_canvas.coords(overlay.waveform_bars[-1])[0]
        self.assertLess(abs(right - last_x), width / len(overlay.waveform_bars) + 2)

        overlay._waveform_peaks = None
        overlay.waveform_bars.clear()
        overlay.waveform_canvas.delete("all")
        old_left, old_right, _ = overlay._waveform_plot_geometry()
        overlay.waveform_canvas.create_line(old_left, 23, old_right, 23, fill="#777777", width=2)
        overlay._fallback_progress_item = overlay.waveform_canvas.create_line(old_left, 23, old_left, 23)
        overlay._playhead_item = overlay.waveform_canvas.create_line(old_left, 16, old_left, 30)
        overlay.set_scale(1.0)
        new_left, new_right, _ = overlay._waveform_plot_geometry()
        fallback_base = overlay.waveform_canvas.find_withtag("fallback_base")
        self.assertEqual(len(fallback_base), 1)
        self.assertEqual(overlay.waveform_canvas.coords(fallback_base[0])[2], new_right)

    def test_collapse_preserves_module_preferences_and_layout(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_presentation_mode("Full")
        before = overlay.layout_settings["lower_order"]
        overlay.toggle_collapse()
        self.assertFalse(overlay.waveform_canvas.winfo_ismapped())
        self.assertTrue(overlay.layout_settings["waveform_visible"])
        overlay.toggle_collapse()
        self.app.update()
        self.assertTrue(overlay.waveform_canvas.winfo_ismapped())
        self.assertEqual(overlay.layout_settings["lower_order"], before)

    def test_lyric_offset_moves_line_and_is_saved_separately(self):
        self.audio_paths[0].with_suffix(".lrc").write_text("[00:00.00] First\n[00:01.00] Second", encoding="utf-8")
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        self.app.controller.toggle_pause()
        deadline = time.monotonic() + 3
        while not overlay._lyric_lines and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        overlay.adjust_lyrics_offset(1)
        self.assertIn("Second", overlay.lyrics_text.get("2.0", "2.end"))
        self.app._save_config()
        config = json.loads(player_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(list(config["lyric_offsets"].values()), [1.0])
        self.assertNotIn("lyric_offsets", config["overlay_layout"])
        close_player(self.app)
        self.app = player_module.MusicPlayer()
        # The delayed saved-playlist restore would replace this test's queue.
        self.app.startup_restore_allowed = False
        self.app._set_overlay_visible(True)
        restored = self.app.overlay
        self.assertTrue(restored._lyrics_enabled)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        self.app.controller.toggle_pause()
        deadline = time.monotonic() + 3
        while not restored._lyric_lines and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("Second", restored.lyrics_text.get("2.0", "2.end"),
                      (restored._lyric_offset, restored.lyrics_text.get("1.0", "end")))

    def test_volume_reflects_controller_and_slider_does_not_loop(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_presentation_mode("Standard")
        with patch.object(self.app.controller, "set_volume", wraps=self.app.controller.set_volume) as set_volume:
            self.app.controller.set_volume(.35)
            self.app.update()
            self.assertEqual(set_volume.call_count, 1)
        self.assertAlmostEqual(overlay.volume_var.get(), .35)
        self.assertEqual(overlay.volume_percent.cget("text"), "35%")
        overlay.volume_button.invoke()
        self.assertTrue(self.app.controller.snapshot().is_muted)
        self.assertEqual(overlay.volume_button.cget("text"), "🔇")
        overlay._set_volume_from_slider("0.6")
        self.assertFalse(self.app.controller.snapshot().is_muted)
        self.assertAlmostEqual(self.app.controller.snapshot().volume, .6)

    def test_muted_state_survives_player_restart(self):
        self.app.controller.set_volume(.45)
        self.app.controller.toggle_mute()
        self.app._save_config()
        close_player(self.app)
        self.app = player_module.MusicPlayer()
        self.assertEqual(self.app.controller.snapshot().volume, 0)
        self.assertTrue(self.app.controller.snapshot().is_muted)
        self.app.controller.toggle_mute()
        self.assertAlmostEqual(self.app.controller.snapshot().volume, .45)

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
        while not overlay._lyric_lines and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertEqual(len(overlay._lyric_lines), 3)
        generation = self.app.controller.snapshot().track_generation
        overlay._on_position(PositionUpdate(generation, 1.2, 2))
        self.assertIn("Second", overlay.lyrics_text.get("2.0", "2.end"))
        self.app.controller.toggle_pause()
        self.assertIn("Second", overlay.lyrics_text.get("2.0", "2.end"))
        overlay._on_position(PositionUpdate(generation, 0.2, 2))
        self.assertIn("First", overlay.lyrics_text.get("2.0", "2.end"))
        self.app.controller.next()
        self.assertNotIn("First", overlay.lyrics_text.get("1.0", "end"))
        self.assertEqual(overlay.lyrics_text.get("1.0", "end").strip(), "Finding lyrics…")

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

    def test_failed_search_again_keeps_clean_local_lyrics(self):
        self.audio_paths[0].with_suffix(".txt").write_text("Local words", encoding="utf-8")
        self.app.lyrics.close()
        self.app.lyrics = LyricsService(cache_dir=Path(self.temp.name) / "lyrics_cache",
                                        embedded_reader=lambda _: None, provider=lambda _: None)
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while "Local words" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        overlay.search_again_lyrics()
        deadline = time.monotonic() + 3
        while overlay._lyrics_request is not None and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("Local words", overlay.lyrics_text.get("1.0", "end"))

    def test_switching_timed_to_plain_clears_click_targets(self):
        self.audio_paths[0].with_suffix(".lrc").write_text("[00:00.00] Timed words", encoding="utf-8")
        self.app.lyrics.close()
        self.app.lyrics = LyricsService(cache_dir=Path(self.temp.name) / "lyrics_cache",
                                        embedded_reader=lambda _: None,
                                        provider=lambda _: {"plainLyrics": "Online plain words", "id": 91})
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while not overlay._lyric_targets and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertTrue(overlay._lyric_targets)
        overlay.search_again_lyrics()
        deadline = time.monotonic() + 3
        while "Online plain words" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("Online plain words", overlay.lyrics_text.get("1.0", "end"))
        self.assertFalse(overlay._lyric_targets)

    def test_choose_match_replaces_current_lyrics_for_active_track(self):
        self.audio_paths[0].with_suffix(".txt").write_text("Local words", encoding="utf-8")
        self.app.lyrics.close()
        self.app.lyrics = LyricsService(cache_dir=Path(self.temp.name) / "lyrics_cache",
                                        embedded_reader=lambda _: None, provider=lambda _: None)
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        candidate = {"id": 42, "trackName": "First", "artistName": "Artist", "albumName": "Album",
                     "duration": 2, "syncedLyrics": "[00:00.00] Chosen words", "plainLyrics": "Chosen words"}
        with patch("lyrics_service.fetch_lrclib_candidates", return_value=(candidate,)):
            overlay.choose_lyrics_match()
            deadline = time.monotonic() + 3
            dialog = None
            while dialog is None and time.monotonic() < deadline:
                self.app.update()
                dialog = next((child for child in overlay.winfo_children()
                               if child.winfo_class() == "Toplevel" and child.title() == "Choose Lyrics Match"), None)
                time.sleep(.01)
        self.assertIsNotNone(dialog)
        button = next(child for child in dialog.winfo_children() if child.winfo_class() == "Button")
        button.invoke()
        deadline = time.monotonic() + 3
        while "Chosen words" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("Chosen words", overlay.lyrics_text.get("1.0", "end"))

    def test_older_manual_choice_cannot_overwrite_later_search(self):
        self.app.lyrics.close()
        self.app.lyrics = LyricsService(cache_dir=Path(self.temp.name) / "lyrics_cache",
                                        embedded_reader=lambda _: None, provider=lambda _: None)
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        self.app.update()
        old_serial = overlay._lyrics_serial
        old_identity = overlay._lyrics_identity
        generation = self.app.controller.snapshot().track_generation
        overlay.search_again_lyrics()
        overlay._apply_chosen_lyrics(LyricsResult("found", "lrclib", plain_text="Old choice"),
                                    old_identity, generation, old_serial)
        self.assertNotIn("Old choice", overlay.lyrics_text.get("1.0", "end"))

    def test_no_lyrics_state_exposes_search_again_action(self):
        self.app.lyrics.close()
        self.app.lyrics = LyricsService(cache_dir=Path(self.temp.name) / "lyrics_cache",
                                        embedded_reader=lambda _: None, provider=lambda _: None)
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while "No lyrics found" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("No lyrics found", overlay.lyrics_text.get("1.0", "end"))
        self.assertTrue(overlay.lyrics_text.tag_ranges("lyrics_action"))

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
        self.assertEqual(overlay.lyrics_text.get("1.0", "end").strip(), "Finding lyrics…")
        release.set()
        deadline = time.monotonic() + 3
        while "New song words" not in overlay.lyrics_text.get("1.0", "end") and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.assertIn("New song words", overlay.lyrics_text.get("1.0", "end"))
        self.assertNotIn("Old song words", overlay.lyrics_text.get("1.0", "end"))
        self.app._set_overlay_visible(False)
        self.assertEqual(overlay.lyrics_text.get("1.0", "end").strip(), "")

    def test_lyrics_panel_shows_neighboring_lines_after_seek(self):
        sidecar = self.audio_paths[0].with_suffix(".lrc")
        sidecar.write_text("\n".join(f"[00:{index:02d}.00] Line {index}" for index in range(30)),
                           encoding="utf-8")
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_lyrics_visible(True)
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 30, "First", "Artist A")])
        self.assertTrue(self.app.controller.play(0))
        deadline = time.monotonic() + 3
        while not overlay._lyric_lines and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        generation = self.app.controller.snapshot().track_generation
        overlay._on_position(PositionUpdate(generation, 25, 30))
        self.app.update_idletasks()
        self.assertIn("Line 25", overlay.lyrics_text.get("2.0", "2.end"))
        overlay._on_position(PositionUpdate(generation, 2, 30))
        self.app.update_idletasks()
        self.assertIn("Line 2", overlay.lyrics_text.get("2.0", "2.end"))

    def test_dragging_lyrics_panel_keeps_the_overlay_in_place(self):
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
        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), original)

    def test_edit_layout_swaps_header_modules_and_restores_normal_drag(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        self.app.update()
        original_position = (overlay.winfo_x(), overlay.winfo_y())
        original_art_x = overlay.art_label.winfo_x()
        overlay.set_edit_layout(True)
        target_x = overlay.title_label.winfo_rootx() + 10
        target_y = overlay.title_label.winfo_rooty() + 10
        overlay.art_label.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        overlay.art_label.event_generate("<ButtonRelease-1>", x=10, y=10, rootx=target_x, rooty=target_y)
        self.app.update()
        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), original_position)
        self.assertGreater(overlay.art_label.winfo_x(), original_art_x)
        self.assertEqual(overlay.layout_settings["header_order"], ["metadata", "art"])
        overlay.set_edit_layout(False)
        overlay.container.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        self.app.update()
        overlay.container.event_generate("<B1-Motion>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()
        overlay.container.event_generate("<ButtonRelease-1>", x=0, y=0, rootx=40, rooty=70)
        self.app.update()
        self.assertEqual((overlay.winfo_x(), overlay.winfo_y()),
                         (original_position[0] - 60, original_position[1] - 30))

    def test_edit_layout_swaps_lower_modules_and_persists_across_restart(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_waveform_visible(True)
        overlay.set_lyrics_visible(True)
        self.app.update()
        original_wave_y = overlay.waveform_canvas.winfo_y()
        overlay.set_edit_layout(True)
        target_x = overlay.lyrics_text.winfo_rootx() + 10
        target_y = overlay.lyrics_text.winfo_rooty() + 10
        overlay.waveform_canvas.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        overlay.waveform_canvas.event_generate("<ButtonRelease-1>", x=10, y=10, rootx=target_x, rooty=target_y)
        self.app.update()
        self.assertGreater(overlay.waveform_canvas.winfo_y(), original_wave_y)
        self.app._save_config()
        close_player(self.app)
        self.app = player_module.MusicPlayer()
        self.app._set_overlay_visible(True)
        self.app.update()
        restored = self.app.overlay
        self.assertEqual(restored.layout_settings["lower_order"], ["lyrics", "waveform"])
        self.assertFalse(restored.edit_layout_enabled)
        self.assertGreater(restored.waveform_canvas.winfo_y(), restored.lyrics_text.winfo_y())

    def test_reset_layout_restores_default_module_order(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        self.app.update()
        overlay.set_edit_layout(True)
        target_x = overlay.title_label.winfo_rootx() + 10
        target_y = overlay.title_label.winfo_rooty() + 10
        overlay.art_label.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        overlay.art_label.event_generate("<ButtonRelease-1>", x=10, y=10, rootx=target_x, rooty=target_y)
        self.assertEqual(overlay.layout_settings["header_order"], ["metadata", "art"])
        overlay.reset_layout()
        self.assertEqual(overlay.layout_settings["header_order"], ["art", "metadata"])
        self.assertFalse(overlay.edit_layout_enabled)

    def test_edit_layout_accepts_drop_on_artist_line(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        self.app.update()
        overlay.set_edit_layout(True)
        target_x = overlay.artist_label.winfo_rootx() + 10
        target_y = overlay.artist_label.winfo_rooty() + 10
        overlay.art_label.event_generate("<ButtonPress-1>", x=10, y=10, rootx=100, rooty=100)
        overlay.art_label.event_generate("<ButtonRelease-1>", x=10, y=10, rootx=target_x, rooty=target_y)
        self.assertEqual(overlay.layout_settings["header_order"], ["metadata", "art"])

    def test_invalid_saved_module_order_uses_defaults(self):
        self.app._set_overlay_visible(True)
        self.app.overlay.close()
        self.app.overlay = None
        self.app._overlay_layout = {"header_order": [{"bad": "value"}, "art"],
                                    "lower_order": ["lyrics", "lyrics"]}
        self.app._set_overlay_visible(True)
        self.app.update()
        self.assertEqual(self.app.overlay.layout_settings["header_order"], ["art", "metadata"])
        self.assertEqual(self.app.overlay.layout_settings["lower_order"], ["waveform", "lyrics"])

    def test_repeated_show_schedules_only_one_monitor_check_and_close_cancels_it(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        scheduled = overlay._monitor_check_job
        self.assertIsNotNone(scheduled)
        overlay.show()
        overlay.show()
        self.assertEqual(overlay._monitor_check_job, scheduled)
        overlay.close()
        pending = set(self.app.tk.call("after", "info"))
        self.assertNotIn(scheduled, pending)

    def test_track_change_transition_stops_when_overlay_hides(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        self.app.controller.replace_queue([TrackInfo(self.audio_paths[0], 2, "First", "Artist A")])
        self.assertTrue(self.app.controller.play(0))
        transition = overlay._transition_job
        self.assertIsNotNone(transition)
        self.app._set_overlay_visible(False)
        self.assertIsNone(overlay._transition_job)
        self.assertNotIn(transition, set(self.app.tk.call("after", "info")))
        self.assertEqual(overlay.title_label.cget("fg"), "#ffffff")

    def test_hiding_overlay_exits_transient_edit_layout_mode(self):
        self.app._set_overlay_visible(True)
        overlay = self.app.overlay
        overlay.set_edit_layout(True)
        self.app._set_overlay_visible(False)
        self.app._set_overlay_visible(True)
        self.assertFalse(overlay.edit_layout_enabled)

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
