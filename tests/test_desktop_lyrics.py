import json
import gc
import os
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import offline_music_player_fixed as player_module
from lyrics_service import LyricsResult, LyricLine
from playback_controller import TrackInfo
from tk_test_support import close_player


@unittest.skipUnless(sys.platform == "win32", "Desktop lyrics needs Windows Tk")
class DesktopLyricsTests(unittest.TestCase):
    def test_cleanup_releases_destroyed_root_and_trace_callbacks(self):
        import weakref
        reference = weakref.ref(self.app)
        self.assertTrue(self.app.search_var.trace_info())
        self._close_app()
        self.assertIsNone(reference())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config_path = Path(self.temp.name) / "config.json"
        for item in (patch.dict(os.environ, {"SDL_AUDIODRIVER": "dummy"}),
                     patch.object(player_module, "CONFIG_PATH", self.config_path),
                     patch.object(player_module, "LEGACY_CONFIG_PATH", Path(self.temp.name) / "legacy.json")):
            item.start()
            self.addCleanup(item.stop)
        self.app = player_module.MusicPlayer()
        self.addCleanup(DesktopLyricsTests._close_app, self)
        self.path = Path(self.temp.name) / "song.wav"
        with wave.open(str(self.path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(8000)
            output.writeframes(b"\0\0" * 80000)
        self.path.with_suffix(".lrc").write_text("[00:01.00] First\n[00:03.00] Second\n[00:05.00] Third", encoding="utf-8")

    def _close_app(self):
        app, self.app = self.app, None
        close_player(app)
        del app
        gc.collect()

    def wait_for_lyrics(self):
        deadline = time.monotonic() + 3
        while not self.app.desktop_lyrics._lines and time.monotonic() < deadline:
            self.app.lyrics.drain()
            self.app.update()
            time.sleep(.01)
        self.assertTrue(self.app.desktop_lyrics._lines)

    def play(self):
        self.app.controller.replace_queue([TrackInfo(self.path, duration=10, title="Song", artist="Artist")])
        self.app.controller.play(0)
        self.wait_for_lyrics()

    def test_lifecycle_reuse_hide_reopen_and_shutdown(self):
        self.app._set_desktop_lyrics_visible(True)
        first = self.app.desktop_lyrics
        self.app._set_desktop_lyrics_visible(True)
        self.assertIs(self.app.desktop_lyrics, first)
        self.app._set_desktop_lyrics_visible(False)
        self.assertEqual(first.state(), "withdrawn")
        self.app._set_desktop_lyrics_visible(True)
        self.assertIs(self.app.desktop_lyrics, first)
        self.app.widget_manager.unregister(player_module.LYRICS_WIDGET_ID)
        self.app._set_desktop_lyrics_visible(True)
        self.assertIsNot(self.app.desktop_lyrics, first)
        second = self.app.desktop_lyrics
        close_player(self.app)
        self.assertTrue(second._closed)

    def test_sync_seek_modes_and_stop(self):
        self.app._set_desktop_lyrics_visible(True)
        self.play()
        widget = self.app.desktop_lyrics
        self.app.controller.seek(3.2)
        self.assertEqual(widget._active_index, 1)
        widget.set_mode("Scrolling")
        self.assertEqual(widget.appearance["mode"], "Scrolling")
        self.assertIn("First", widget.text.get("1.0", "end"))
        widget.set_mode("Karaoke")
        self.assertEqual(widget.appearance["mode"], "Karaoke")
        self.app.controller.toggle_pause()
        self.assertEqual(widget._active_index, 1)
        self.app.controller.toggle_pause()
        self.app.controller.seek(5.2)
        self.assertEqual(widget._active_index, 2)
        self.app.controller.stop()
        self.assertIn("Nothing playing", widget.text.get("1.0", "end"))

    def test_rapid_track_change_ignores_old_result_and_coexists_with_overlay(self):
        self.app._set_overlay_visible(True)
        self.app.overlay.set_lyrics_visible(True)
        self.app._set_desktop_lyrics_visible(True)
        widget = self.app.desktop_lyrics
        self.play()
        old_identity = widget._identity
        other = Path(self.temp.name) / "other.wav"
        with wave.open(str(other), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(8000)
            output.writeframes(b"\0\0" * 80000)
        self.app.controller.sync_queue([*self.app.tracks, TrackInfo(other, duration=10, title="Other", artist="Artist")])
        self.app.controller.play(1)
        self.assertNotEqual(widget._identity, old_identity)
        widget._on_shared_result(self.app.controller.snapshot().queue[0],
                                 LyricsResult("found", "sidecar", (LyricLine(0, "Stale"),)))
        self.assertNotIn("Stale", widget.text.get("1.0", "end"))
        self.assertIsNotNone(self.app.overlay)

    def test_settings_geometry_visibility_and_offsets_persist(self):
        self.app._set_desktop_lyrics_visible(True)
        widget = self.app.desktop_lyrics
        widget.set_mode("Scrolling")
        widget._set_option("font_size", 20)
        widget.set_topmost(False)
        widget.set_locked(True)
        widget.geometry("500x220+100+150")
        self.app.update()
        if widget._save_job is not None:
            widget.after_cancel(widget._save_job)
            widget._save_job = None
        widget._persist_geometry()
        self.app._save_config()
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        record = data["widgets"]["instances"][player_module.LYRICS_WIDGET_ID]
        self.assertEqual(record["settings"]["font_size"], 20)
        self.assertEqual(record["placement"]["width"], 500)
        self.assertFalse(record["topmost"])
        self.assertTrue(record["locked"])
        self.assertTrue(record["visible"])
        self.assertIn("desktop_overlay", data["widgets"]["instances"])

    def test_malformed_appearance_uses_defaults(self):
        close_player(self.app)
        self.config_path.write_text(json.dumps({"widgets": {"version": 1, "instances": {
            player_module.LYRICS_WIDGET_ID: {"type": "desktop_lyrics", "visible": True,
                "settings": {"font_size": "NaN", "active_color": "invalid-color", "mode": []},
                "placement": {"width": -10, "height": 999999, "x_ratio": "bad"}}}}}), encoding="utf-8")
        self.app = player_module.MusicPlayer()
        self.app.update()
        widget = self.app.desktop_lyrics
        self.assertIsNotNone(widget)
        self.assertEqual(widget.appearance["font_size"], 14)
        self.assertEqual(widget.appearance["mode"], "Compact")
        self.assertEqual(widget.appearance["active_color"], "#65c8ff")

    def test_shared_offset_updates_overlay_and_widget(self):
        self.app._set_overlay_visible(True)
        self.app.overlay.set_lyrics_visible(True)
        self.app._set_desktop_lyrics_visible(True)
        self.play()
        self.app.desktop_lyrics.adjust_offset(.5)
        self.assertEqual(self.app.overlay._lyric_offset, .5)
        self.app.overlay.adjust_lyrics_offset(.5)
        self.assertEqual(self.app.desktop_lyrics._offset, 1.0)
