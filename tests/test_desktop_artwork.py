import io
import gc
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from overlay_resources import ArtworkService
from playback_controller import PlaybackController, TrackInfo
from widget_manager import WidgetManager
from tk_test_support import close_player


class Backend:
    def load(self, path): pass
    def play(self, **kwargs): pass
    def stop_safely(self): pass
    def pause(self): pass
    def unpause(self): pass


class DesktopArtworkTests(unittest.TestCase):
    def setUp(self):
        from desktop_artwork import DesktopArtwork
        self.widget_class = DesktopArtwork
        self.root = tk.Tk()
        self.root.withdraw()
        self.controller = PlaybackController(Backend())
        self.manager = WidgetManager({})
        self.calls = []
        def extract(path):
            self.calls.append(path)
            if path.name == 'missing.wav': return None
            if path.name == 'corrupt.wav': return b'corrupt'
            output = io.BytesIO()
            Image.new('RGB', (400, 200), 'red' if path.name == 'a.wav' else 'blue').save(output, 'PNG')
            return output.getvalue()
        self.artwork = ArtworkService(extract=extract)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.manager.close()
        self.artwork.close()
        self.controller.close()
        self.root.destroy()
        self.root = None
        self.manager = None
        gc.collect()  # Tk interpreters must be finalized on their owner thread.

    def create(self, widget_id='desktop_artwork'):
        widget = self.widget_class(self.root, widget_id, self.manager, self.controller,
                                   self.artwork, lambda: self.manager.hide(widget_id))
        self.manager.register(widget_id, widget, 'desktop_artwork')
        self.manager.show(widget_id)
        self.root.update()
        return widget

    def play(self, name):
        self.controller.replace_queue([TrackInfo(Path(name), duration=10)])
        self.controller.play(0)

    def wait(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.artwork.drain()
            self.root.update()
            time.sleep(.01)
        self.assertTrue(predicate())

    def test_track_change_stop_and_fallback(self):
        widget = self.create()
        self.play('a.wav')
        self.wait(lambda: widget._source is not None)
        self.assertEqual(widget._source.getpixel((0, 0))[:3], (255, 0, 0))
        self.play('b.wav')
        self.wait(lambda: widget._source is not None)
        self.assertEqual(widget._source.getpixel((0, 0))[:3], (0, 0, 255))
        for name in ('missing.wav', 'corrupt.wav'):
            self.play(name)
            self.wait(lambda: widget._message == 'No artwork')
            self.assertIsNone(widget._photo)
        self.controller.stop()
        self.assertEqual(widget._message, 'Nothing playing')

    def test_stale_callback_cannot_replace_current_track(self):
        widget = self.create()
        self.play('a.wav')
        callback = self.artwork._callbacks[widget._request]
        self.play('b.wav')
        self.wait(lambda: widget._source is not None)
        stale = io.BytesIO()
        Image.new('RGB', (100, 100), 'red').save(stale, 'PNG')
        callback(stale.getvalue())
        self.assertEqual(widget._source.getpixel((0, 0))[:3], (0, 0, 255))
        self.manager.hide(widget.widget_id)
        callback(stale.getvalue())
        self.assertIsNone(widget._source)
        self.manager.unregister(widget.widget_id)
        callback(stale.getvalue())
        self.assertIsNone(widget._photo)

    def test_lifecycle_cleanup_and_recreate(self):
        widget = self.create()
        self.manager.hide(widget.widget_id)
        self.assertEqual(widget.state(), 'withdrawn')
        self.manager.show(widget.widget_id)
        self.play('a.wav')
        self.wait(lambda: widget._source is not None)
        self.manager.unregister(widget.widget_id)
        self.assertTrue(widget._closed)
        self.assertEqual(len(self.controller._state_subscribers), 0)
        self.assertIsNone(widget._photo)
        other = self.create()
        self.assertIsNot(other, widget)
        with self.assertRaises(ValueError):
            self.manager.register(other.widget_id, other)
        self.manager.close()
        self.assertTrue(other._closed)

    def test_settings_geometry_and_instances_are_independent(self):
        first, second = self.create(), self.create('artwork-2')
        first.set_mode('Disc')
        first.set_option('border_visible', True)
        first.set_option('border_color', '#12abcd')
        first.set_opacity(.8)
        first.set_topmost(False)
        first.set_locked(True)
        first.geometry('340x280+100+150')
        self.root.update()
        first._persist_geometry()
        saved = self.manager.export_config()
        record = saved['instances']['desktop_artwork']
        self.assertEqual(record['placement']['width'], 340)
        self.assertEqual(record['placement']['height'], 280)
        self.assertEqual(record['settings']['mode'], 'Disc')
        self.assertEqual(record['opacity'], .8)
        self.assertTrue(record['locked'])
        self.assertFalse(record['topmost'])
        self.assertEqual(second.appearance['mode'], 'Square')
        self.play('a.wav')
        self.wait(lambda: first._source is not None and second._source is not None)
        self.assertEqual(self.calls, [Path('a.wav')])
        self.wait(lambda: first._photo is not None and second._photo is not None)
        self.assertIsNot(first._photo, second._photo)
        first._start_drag(SimpleNamespace(x_root=1, y_root=1))
        self.assertIsNone(first._drag_origin)
        self.manager.unregister(first.widget_id)
        restored = self.create()
        self.assertEqual(restored.appearance['mode'], 'Disc')
        self.assertEqual(restored.appearance['border_color'], '#12abcd')

    def test_resize_reuses_source_and_modes_preserve_shape(self):
        widget = self.create()
        self.play('a.wav')
        self.wait(lambda: widget._source is not None)
        for mode in ('Square', 'Rounded', 'Disc', 'Minimal'):
            widget.set_mode(mode)
            widget.geometry('400x300')
            self.root.update()
            widget._render()
            self.assertIsNotNone(widget._photo)
        self.assertEqual(self.calls, [Path('a.wav')])
        widget.set_option('fit_mode', 'Cover')
        widget._render()
        self.assertEqual(self.calls, [Path('a.wav')])

    def test_malformed_settings_are_safe(self):
        self.manager.update_settings('desktop_artwork', {'settings': {
            'mode': [], 'corner_radius': 'nan', 'border_color': 'bad-color',
            'border_thickness': [], 'fit_mode': {}, 'background_visible': 'false'}})
        widget = self.create()
        self.assertEqual(widget.appearance['mode'], 'Square')
        self.assertEqual(widget.appearance['corner_radius'], 24)
        self.assertEqual(widget.appearance['border_color'], '#ffffff')
        self.assertTrue(widget.appearance['background_visible'])

    def test_negative_monitor_placement_and_disconnected_recovery(self):
        from unittest.mock import patch
        from overlay_placement import MonitorWorkArea
        left = MonitorWorkArea('LEFT', -1000, 0, 0, 800)
        primary = MonitorWorkArea('PRIMARY', 0, 0, 1200, 900, True)
        with patch('desktop_artwork.monitor_work_areas', return_value=[left, primary]):
            widget = self.create()
            widget.geometry('250x200+-800+100')
            self.root.update()
            widget._persist_geometry()
            self.assertEqual(self.manager.get_settings(widget.widget_id)['placement']['monitor'], 'LEFT')
            self.manager.unregister(widget.widget_id)
            restored = self.create()
            self.assertEqual(restored.winfo_x(), -800)
            self.assertEqual(restored.winfo_width(), 250)
            self.manager.hide(restored.widget_id)
        with patch('desktop_artwork.monitor_work_areas', return_value=[primary]):
            self.manager.show(restored.widget_id)
            self.root.update()
            self.assertGreaterEqual(restored.winfo_x(), 0)
            self.assertLessEqual(restored.winfo_x() + restored.winfo_width(), 1200)

    def test_oversized_window_recovers_resize_grip_inside_monitor(self):
        from unittest.mock import patch
        from overlay_placement import MonitorWorkArea
        with patch('desktop_artwork.monitor_work_areas', return_value=[MonitorWorkArea('SMALL', 0, 0, 500, 400, True)]):
            widget = self.create()
            widget.geometry('700x600+0+0')
            self.root.update()
            widget._persist_geometry()
            self.root.update()
            self.assertLessEqual(widget.winfo_width(), 500)
            self.assertLessEqual(widget.winfo_height(), 400)

    def test_pause_and_other_state_updates_do_not_request_again(self):
        widget = self.create()
        self.play('missing.wav')
        self.wait(lambda: widget._message == 'No artwork')
        self.controller.toggle_pause()
        self.controller.set_shuffle(True)
        self.controller.set_repeat(2)
        self.assertIsNone(widget._request)
        self.assertEqual(self.calls, [Path('missing.wav')])
        self.manager.hide(widget.widget_id)
        self.play('b.wav')
        self.assertIsNone(widget._request)
        self.manager.show(widget.widget_id)
        self.wait(lambda: widget._source is not None)
        self.assertEqual(widget._source.getpixel((0, 0))[:3], (0, 0, 255))

    def test_size_presets_preserve_settings_and_reuse_artwork(self):
        from unittest.mock import patch
        from overlay_placement import MonitorWorkArea
        with patch('desktop_artwork.monitor_work_areas', return_value=[MonitorWorkArea('PRIMARY', 0, 0, 1400, 1000, True)]):
            widget = self.create()
            widget.set_mode('Rounded')
            widget.set_option('fit_mode', 'Cover')
            widget.set_option('border_visible', True)
            widget.set_opacity(.8)
            widget.set_locked(True)
            self.play('a.wav')
            self.wait(lambda: widget._source is not None)
            before = self.manager.get_settings(widget.widget_id)
            with patch('desktop_artwork.window_dpi_scale', return_value=1.5):
                for name, expected in [('Small', 240), ('Medium', 384), ('Large', 576), ('Extra Large', 768)]:
                    widget.set_size_preset(name)
                    self.root.update()
                    self.assertEqual((widget.winfo_width(), widget.winfo_height()), (expected, expected))
                    record = self.manager.get_settings(widget.widget_id)
                    self.assertEqual(record['placement']['width'], expected)
                    self.assertEqual(record['placement']['height'], expected)
                    for key in ('settings', 'opacity', 'locked', 'topmost'):
                        self.assertEqual(record[key], before[key])
            self.assertEqual(self.calls, [Path('a.wav')])
            widget.set_locked(False)
            widget._start_resize(SimpleNamespace(x_root=0, y_root=0))
            widget._resize(SimpleNamespace(x_root=-20, y_root=-30))
            self.root.update()
            self.assertEqual((widget.winfo_width(), widget.winfo_height()), (748, 738))

    def test_preset_clamps_to_small_monitor_and_keeps_position_visible(self):
        from unittest.mock import patch
        from overlay_placement import MonitorWorkArea
        with patch('desktop_artwork.monitor_work_areas', return_value=[MonitorWorkArea('LEFT', -400, 0, 0, 300)]), patch('desktop_artwork.window_dpi_scale', return_value=2):
            widget = self.create()
            widget.set_size_preset('Extra Large')
            self.root.update()
            self.assertEqual((widget.winfo_width(), widget.winfo_height()), (300, 300))
            self.assertGreaterEqual(widget.winfo_x(), -400)
            self.assertLessEqual(widget.winfo_x() + widget.winfo_width(), 0)

    def test_reset_centers_current_monitor_and_preserves_locked_appearance(self):
        from unittest.mock import patch
        from overlay_placement import MonitorWorkArea
        with patch('desktop_artwork.monitor_work_areas', return_value=[MonitorWorkArea('LEFT', -1000, 0, 0, 800), MonitorWorkArea('PRIMARY', 0, 0, 1200, 900, True)]):
            widget = self.create()
            widget.set_mode('Minimal')
            widget.set_locked(True)
            widget.geometry('200x160+-900+100')
            self.root.update()
            before = self.manager.get_settings(widget.widget_id)
            widget.reset_placement()
            self.root.update()
            self.assertEqual((widget.winfo_x(), widget.winfo_y()), (-600, 320))
            saved = self.manager.get_settings(widget.widget_id)
            self.assertEqual(saved['placement']['monitor'], 'LEFT')
            self.assertEqual(saved['placement']['x_ratio'], .5)
            self.assertEqual(saved['settings'], before['settings'])
            self.assertTrue(saved['locked'])

    def test_reset_recovers_missing_monitor_and_offscreen_window(self):
        from unittest.mock import patch
        from overlay_placement import MonitorWorkArea
        self.manager.update_settings('desktop_artwork', {'placement': {'monitor': 'REMOVED'}})
        with patch('desktop_artwork.monitor_work_areas', return_value=[MonitorWorkArea('LEFT', -1000, 0, 0, 800), MonitorWorkArea('PRIMARY', 0, 0, 1200, 900, True)]):
            widget = self.create()
            widget.geometry('200x160+-5000+-5000')
            self.root.update()
            widget.reset_placement()
            self.root.update()
            self.assertEqual((widget.winfo_x(), widget.winfo_y()), (500, 370))
            self.assertEqual(self.manager.get_settings(widget.widget_id)['placement']['monitor'], 'PRIMARY')


class ArtworkRenderingTests(unittest.TestCase):
    def test_contain_cover_and_mask_pixels(self):
        from desktop_artwork import DEFAULT_APPEARANCE, prepare_display
        source = Image.new('RGBA', (400, 200), 'red')
        contain = prepare_display(source, 100, DEFAULT_APPEARANCE, (255, 255, 255, 255))
        self.assertEqual(contain.getpixel((50, 0))[3], 0)
        self.assertEqual(contain.getpixel((50, 50))[:3], (255, 0, 0))
        for mode in ('Rounded', 'Disc'):
            rendered = prepare_display(source, 100, {**DEFAULT_APPEARANCE, 'mode': mode, 'fit_mode': 'Cover'}, (255, 255, 255, 255))
            self.assertEqual(rendered.getpixel((0, 0))[3], 0)
            self.assertEqual(rendered.getpixel((50, 50))[3], 255)
        covered = prepare_display(source, 100, {**DEFAULT_APPEARANCE, 'fit_mode': 'Cover'}, (255, 255, 255, 255))
        self.assertEqual(covered.getpixel((50, 0))[3], 255)


class ArtworkApplicationTests(unittest.TestCase):
    def setUp(self):
        from test_desktop_lyrics import DesktopLyricsTests
        DesktopLyricsTests.setUp(self)

    def test_menu_lifecycle_and_three_windows_coexist(self):
        self.app._set_overlay_visible(True)
        self.app._set_desktop_lyrics_visible(True)
        self.app._set_desktop_artwork_visible(True)
        first = self.app.desktop_artwork
        self.app._set_desktop_artwork_visible(True)
        self.assertIs(self.app.desktop_artwork, first)
        self.assertIsNotNone(self.app.overlay)
        self.assertIsNotNone(self.app.desktop_lyrics)
        self.app._set_desktop_artwork_visible(False)
        self.assertEqual(first.state(), 'withdrawn')
        self.app._set_desktop_artwork_visible(True)
        self.assertIs(self.app.desktop_artwork, first)
        close_player(self.app)
        self.assertTrue(first._closed)

    def test_visible_custom_instances_restore_on_restart(self):
        self.app._set_desktop_artwork_visible(True, 'custom-art')
        widget = self.app.widget_manager.get_widget('custom-art')
        widget.set_mode('Rounded')
        self.app._save_config()
        close_player(self.app)
        import offline_music_player_fixed as player_module
        self.app = player_module.MusicPlayer()
        restored = self.app.widget_manager.get_widget('custom-art')
        self.assertIsNotNone(restored)
        self.assertEqual(restored.appearance['mode'], 'Rounded')

    def test_shutdown_flushes_pending_geometry(self):
        import json
        self.app._set_desktop_artwork_visible(True)
        self.app.desktop_artwork.geometry('355x275+140+160')
        self.app.update()
        close_player(self.app)
        record = json.loads(self.config_path.read_text())['widgets']['instances']['desktop_artwork']
        self.assertEqual(record['placement']['width'], 355)
        self.assertEqual(record['placement']['height'], 275)
        self.assertTrue(record['visible'])

    def test_main_menu_can_recover_hidden_locked_artwork(self):
        self.app._set_desktop_artwork_visible(True)
        widget = self.app.desktop_artwork
        widget.set_locked(True)
        widget.geometry('200x160+-5000+-5000')
        self.app.update()
        self.app._set_desktop_artwork_visible(False)
        self.app._reset_desktop_artwork_placement()
        self.app.update()
        self.assertEqual(widget.state(), 'normal')
        self.assertTrue(widget._settings['locked'])
        self.assertTrue(self.app.widget_manager.get_settings(widget.widget_id)['visible'])
        monitors = widget._monitors()
        from overlay_placement import Rect, monitor_for_rect, clamp_rect
        rect = Rect(widget.winfo_x(), widget.winfo_y(), widget.winfo_width(), widget.winfo_height())
        self.assertEqual(clamp_rect(rect, monitor_for_rect(rect, monitors)), rect)
