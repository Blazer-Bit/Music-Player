import gc
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from overlay_placement import MonitorWorkArea
from playback_controller import PlaybackController, TrackInfo, PositionUpdate
from widget_manager import WidgetManager
from test_playback_controller import FakeMusicBackend
from tk_test_support import close_player


class DesktopControlsTests(unittest.TestCase):
    def setUp(self):
        from desktop_controls import DesktopControls
        self.widget_class = DesktopControls
        self.root = tk.Tk()
        self.root.withdraw()
        self.backend = FakeMusicBackend()
        self.controller = PlaybackController(self.backend)
        self.controller.start()
        self.manager = WidgetManager({})
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.manager.close()
        self.controller.close()
        self.root.destroy()
        self.root = self.manager = None
        gc.collect()

    def create(self, widget_id='desktop_controls'):
        widget = self.widget_class(self.root, widget_id, self.manager, self.controller,
                                   lambda: self.manager.hide(widget_id))
        self.manager.register(widget_id, widget, 'desktop_controls')
        self.manager.show(widget_id)
        self.root.update()
        return widget

    def load(self, duration=100):
        self.controller.replace_queue([TrackInfo(Path('a.wav'), duration=duration), TrackInfo(Path('b.wav'), duration=100)])

    def test_transport_and_empty_queue(self):
        widget = self.create()
        widget.play_pause_button.invoke()
        self.assertEqual(self.controller.snapshot().status, 'stopped')
        self.assertEqual(str(widget.play_pause_button['state']), 'disabled')
        self.load()
        widget.play_pause_button.invoke()
        self.assertEqual(self.controller.snapshot().status, 'playing')
        widget.play_pause_button.invoke()
        self.assertEqual(self.controller.snapshot().status, 'paused')
        widget.play_pause_button.invoke()
        widget.next_button.invoke()
        self.assertEqual(self.controller.snapshot().track.path, Path('b.wav'))
        widget.previous_button.invoke()
        self.assertEqual(self.controller.snapshot().track.path, Path('a.wav'))
        self.controller.stop()
        self.assertEqual(widget.play_pause_button['text'], '▶')
        self.assertEqual(widget.seek_var.get(), 0)

    def test_external_state_and_shared_instances(self):
        first, second = self.create(), self.create('controls-2')
        second.set_option('layout', 'Compact')
        self.load()
        first.play_pause_button.invoke()
        self.assertEqual(second.play_pause_button['text'], '⏸')
        second.play_pause_button.invoke()
        self.assertEqual(first.play_pause_button['text'], '▶')
        self.assertIs(first.controller, second.controller)
        self.controller.replace_queue([])
        self.assertEqual(str(first.previous_button['state']), 'disabled')
        self.assertEqual(str(second.next_button['state']), 'disabled')

    def test_hide_reopen_subscriptions_and_close_cleanup(self):
        widget = self.create()
        self.manager.show(widget.widget_id)
        self.assertEqual(len(self.controller._state_subscribers), 1)
        self.assertEqual(len(self.controller._position_subscribers), 1)
        self.load()
        self.controller.play()
        self.manager.hide(widget.widget_id)
        self.assertEqual(len(self.controller._state_subscribers), 0)
        self.assertEqual(len(self.controller._position_subscribers), 0)
        self.assertIsNone(widget._save_job)
        self.controller.toggle_pause()
        self.assertEqual(widget.play_pause_button['text'], '⏸')
        self.manager.show(widget.widget_id)
        self.assertEqual(widget.play_pause_button['text'], '▶')
        with self.assertRaises(ValueError):
            self.manager.register(widget.widget_id, widget)
        self.manager.unregister(widget.widget_id)
        self.assertTrue(widget._closed)
        self.assertEqual(len(self.controller._state_subscribers), 0)
        recreated = self.create()
        self.assertIsNot(recreated, widget)
        self.manager.close()
        self.assertTrue(recreated._closed)

    def test_position_and_seek_drag_commits_once_without_snapback(self):
        widget = self.create()
        self.load()
        self.controller.play()
        self.backend.position_ms = 12000
        self.controller.poll()
        self.assertEqual(widget.seek_var.get(), 12)
        start = widget.seek_slider.coords(0)[0]
        end = widget.seek_slider.coords(100)[0]
        event = SimpleNamespace(x=round(start + (end - start) * .7))
        widget._seek_press(event)
        self.backend.position_ms = 14000
        self.controller.poll()
        self.assertAlmostEqual(widget.seek_var.get(), 70, delta=1)
        self.assertEqual(self.controller.snapshot().position_s, 14)
        with patch.object(self.controller, 'seek', wraps=self.controller.seek) as seek:
            widget._seek_release(event)
            self.assertEqual(seek.call_count, 1)
        self.assertAlmostEqual(self.controller.snapshot().position_s, 70, delta=1)
        self.assertEqual(widget.seek_var.get(), self.controller.snapshot().position_s)

    def test_track_change_and_stop_discard_seek_drag(self):
        widget = self.create()
        self.load()
        self.controller.play()
        event = SimpleNamespace(x=100)
        widget._seek_press(event)
        self.controller.next()
        with patch.object(self.controller, 'seek', wraps=self.controller.seek) as seek:
            widget._seek_release(event)
            self.assertEqual(seek.call_count, 0)
        widget._seek_press(event)
        self.controller.stop()
        widget._seek_release(event)
        self.assertEqual(self.controller.snapshot().position_s, 0)
        self.assertIsNone(widget._seek_generation)

    def test_unknown_and_invalid_duration_disables_seeking(self):
        widget = self.create()
        for duration in (0, -20, float('nan'), float('inf')):
            self.load(duration)
            self.controller.play()
            self.assertEqual(str(widget.seek_slider['state']), 'disabled')
            widget._seek_press(SimpleNamespace(x=100))
            widget._seek_release(SimpleNamespace(x=100))
            self.assertEqual(self.controller.snapshot().position_s, 0)
            self.assertIn('--:--', widget.time_var.get())

    def test_failed_seek_returns_to_authoritative_position(self):
        widget = self.create()
        self.load()
        self.controller.play()
        self.controller.seek(10)
        event = SimpleNamespace(x=180)
        widget._seek_press(event)
        self.backend.fail_seek = True
        widget._seek_release(event)
        self.assertEqual(widget.seek_var.get(), 10)
        self.assertIsNone(widget._seek_generation)

    def test_volume_and_mute_synchronize_without_feedback(self):
        first, second = self.create(), self.create('controls-2')
        with patch.object(self.controller, 'set_volume', wraps=self.controller.set_volume) as set_volume:
            first._volume_changed('.35')
            self.root.update()
            self.assertEqual(set_volume.call_count, 1)
        self.assertEqual(second.volume_var.get(), .35)
        second.mute_button.invoke()
        self.assertEqual(first.volume_var.get(), 0)
        self.assertTrue(self.controller.snapshot().is_muted)
        first.mute_button.invoke()
        self.assertEqual(second.volume_var.get(), .35)
        self.controller.set_volume(.8)
        self.root.update()
        self.assertEqual((first.volume_var.get(), second.volume_var.get()), (.8, .8))

    def test_fractional_external_volume_does_not_write_back_rounded_values(self):
        first, second = self.create(), self.create('controls-2')
        for volume in (.345, .333, .123456):
            with patch.object(self.controller, 'set_volume', wraps=self.controller.set_volume) as set_volume:
                self.controller.set_volume(volume)
                self.root.update()
                self.assertEqual(set_volume.call_count, 1)
            self.assertEqual(self.controller.snapshot().volume, volume)
            self.assertAlmostEqual(first.volume_var.get(), volume, places=6)
            self.assertAlmostEqual(second.volume_var.get(), volume, places=6)

    def test_failed_volume_command_restores_authoritative_value(self):
        widget = self.create()
        original = self.controller.snapshot().volume
        with patch.object(self.backend, 'set_volume', side_effect=RuntimeError('volume failed')):
            widget.volume_slider.set(.2)
            self.root.update()
        self.assertEqual(self.controller.snapshot().volume, original)
        self.assertEqual(widget.volume_var.get(), original)

    def test_layout_switch_preserves_widgets_playback_and_settings(self):
        widget = self.create()
        self.load()
        self.controller.play()
        button = widget.play_pause_button
        for layout in ('Compact', 'Vertical', 'Horizontal'):
            widget.set_option('layout', layout)
            self.root.update()
            self.assertIs(widget.play_pause_button, button)
            self.assertEqual(self.controller.snapshot().status, 'playing')
            self.assertEqual(self.manager.get_settings(widget.widget_id)['settings']['layout'], layout)
            self.assertTrue(widget.previous_button.winfo_ismapped())
            self.assertTrue(widget.next_button.winfo_ismapped())
        widget.set_option('layout', 'Compact')
        self.root.update()
        self.assertFalse(widget.volume_slider.winfo_ismapped())
        self.assertFalse(widget.seek_slider.winfo_ismapped())

    def test_optional_shuffle_repeat_reflect_controller(self):
        widget = self.create()
        self.assertFalse(widget.shuffle_button.winfo_ismapped())
        widget.set_option('show_shuffle', True)
        widget.set_option('show_repeat', True)
        self.root.update()
        widget.shuffle_button.invoke()
        widget.repeat_button.invoke()
        self.assertTrue(self.controller.snapshot().shuffle_enabled)
        self.assertEqual(self.controller.snapshot().repeat_mode, 1)
        self.controller.set_repeat(2)
        self.assertIn('1', widget.repeat_button['text'])

    def test_lock_blocks_handle_drag_but_not_transport(self):
        widget = self.create()
        widget.set_locked(True)
        event = SimpleNamespace(x_root=100, y_root=100)
        widget._start_drag(event)
        self.assertIsNone(widget._drag_origin)
        self.assertFalse(widget.resize_grip.winfo_ismapped())
        self.load()
        widget.play_pause_button.invoke()
        self.assertEqual(self.controller.snapshot().status, 'playing')
        self.assertFalse(widget.play_pause_button.bind('<B1-Motion>'))

    def test_settings_geometry_and_monitor_recovery(self):
        monitors = [MonitorWorkArea('LEFT', -1600, 0, 0, 1000), MonitorWorkArea('PRIMARY', 0, 0, 1600, 1000, True)]
        with patch('desktop_controls.monitor_work_areas', return_value=monitors):
            widget = self.create()
            widget.set_option('layout', 'Compact')
            widget.set_option('accent_color', '#abcdef')
            widget.set_opacity(.75)
            widget.set_topmost(False)
            widget.set_locked(True)
            widget.geometry('400x160+-1200+100')
            self.root.update()
            widget._persist_geometry()
            self.manager.unregister(widget.widget_id)
            widget = self.create()
            self.assertEqual((widget.winfo_x(), widget.winfo_width(), widget.winfo_height()), (-1200, 400, 160))
            self.assertEqual(widget.appearance['accent_color'], '#abcdef')
            self.assertAlmostEqual(float(widget.attributes('-alpha')), .75)
            self.assertFalse(widget.attributes('-topmost'))
            self.assertTrue(widget._settings['locked'])
            self.manager.hide(widget.widget_id)
        with patch('desktop_controls.monitor_work_areas', return_value=monitors[1:]):
            self.manager.show(widget.widget_id)
            widget.reset_placement()
            self.root.update()
            self.assertGreaterEqual(widget.winfo_x(), 0)
            self.assertLessEqual(widget.winfo_x() + widget.winfo_width(), 1600)

    def test_malformed_settings_recover(self):
        self.manager.update_settings('desktop_controls', {'settings': {
            'layout': [], 'background_color': 'bad color', 'icon_size': 'nan',
            'control_spacing': [], 'show_volume': 'false', 'future': {'preserve': True}}})
        widget = self.create()
        self.assertEqual(widget.appearance['layout'], 'Horizontal')
        self.assertEqual(widget.appearance['icon_size'], 16)
        self.assertEqual(widget.appearance['background_color'], '#202020')
        self.assertTrue(widget.appearance['show_volume'])
        self.assertEqual(widget.appearance['future'], {'preserve': True})

    def test_hide_during_drag_cancels_seek_and_reopen_has_current_position(self):
        widget = self.create()
        self.load()
        self.controller.play()
        widget._seek_press(SimpleNamespace(x=180))
        self.manager.hide(widget.widget_id)
        with patch.object(self.controller, 'seek', wraps=self.controller.seek) as seek:
            widget._seek_release(SimpleNamespace(x=180))
            self.assertEqual(seek.call_count, 0)
        self.controller.seek(22)
        self.manager.show(widget.widget_id)
        self.assertEqual(widget.seek_var.get(), 22)

    def test_layout_minimum_prevents_button_overlap_and_progress_items_are_reused(self):
        widget = self.create()
        widget.set_option('show_shuffle', True)
        widget.set_option('show_repeat', True)
        widget.set_option('icon_size', 28)
        widget.set_option('control_spacing', 16)
        for layout in ('Horizontal', 'Compact', 'Vertical'):
            widget.set_option('layout', layout)
            widget.geometry('1x1')
            self.root.update()
            visible = [button for button in widget.buttons if button.winfo_ismapped()]
            for before, after in zip(visible, visible[1:]):
                if layout == 'Vertical':
                    self.assertLessEqual(before.winfo_y() + before.winfo_height(), after.winfo_y())
                else:
                    self.assertLessEqual(before.winfo_x() + before.winfo_width(), after.winfo_x())
            for button in visible:
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), widget.winfo_rootx() + widget.winfo_width())
                self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), widget.winfo_rooty() + widget.winfo_height())
        self.load()
        self.controller.play()
        items = widget.progress.find_all()
        for position in (1000, 2000, 3000):
            self.backend.position_ms = position
            self.controller.poll()
        self.assertEqual(widget.progress.find_all(), items)

    def test_background_off_retains_opaque_clickable_controls(self):
        widget = self.create()
        widget.set_option('background_visible', False)
        self.assertEqual(widget.body['bg'], widget.appearance['button_color'])
        self.assertEqual(widget.attributes('-transparentcolor'), '')

    def test_thin_progress_does_not_expand_compact_minimum_width(self):
        widget = self.create()
        widget.set_option('layout', 'Compact')
        widget.set_option('show_progress', False)
        without_progress = widget.winfo_reqwidth()
        widget.set_option('show_progress', True)
        self.root.update()
        self.assertEqual(widget.winfo_reqwidth(), without_progress)

    def test_native_slider_events_seek_once_and_adjust_shared_volume_without_dragging_window(self):
        first, second = self.create(), self.create('controls-2')
        self.load()
        self.controller.play()
        left, right = first.seek_slider.coords(0)[0], first.seek_slider.coords(100)[0]
        x = round(left + (right - left) * .6)
        with patch.object(self.controller, 'seek', wraps=self.controller.seek) as seek:
            first.seek_slider.event_generate('<ButtonPress-1>', x=x, y=10)
            self.root.update()
            self.assertEqual(self.controller.snapshot().position_s, 0)
            first.seek_slider.event_generate('<ButtonRelease-1>', x=x, y=10)
            self.root.update()
            self.assertEqual(seek.call_count, 1)
        self.assertAlmostEqual(second.seek_var.get(), 60, delta=1)
        start_x, y = first.volume_slider.coords(.7)
        target_x = first.volume_slider.coords(.2)[0]
        first.volume_slider.event_generate('<ButtonPress-1>', x=start_x, y=y)
        first.volume_slider.event_generate('<B1-Motion>', x=target_x, y=y)
        first.volume_slider.event_generate('<ButtonRelease-1>', x=target_x, y=y)
        self.root.update()
        self.assertAlmostEqual(self.controller.snapshot().volume, .2, delta=.02)
        self.assertEqual(second.volume_var.get(), self.controller.snapshot().volume)
        self.assertIsNone(first._drag_origin)

    def test_stale_position_generation_is_ignored(self):
        widget = self.create()
        self.load()
        self.controller.play()
        old_generation = self.controller.snapshot().track_generation
        self.controller.next()
        self.controller.seek(20)
        widget._on_position(PositionUpdate(old_generation, 90, 100))
        self.assertEqual(widget.seek_var.get(), 20)


class ControlsApplicationTests(unittest.TestCase):
    def setUp(self):
        from test_desktop_lyrics import DesktopLyricsTests
        DesktopLyricsTests.setUp(self)

    def test_all_four_windows_coexist_and_default_is_reused(self):
        self.app._set_overlay_visible(True)
        self.app._set_desktop_lyrics_visible(True)
        self.app._set_desktop_artwork_visible(True)
        self.app._set_desktop_controls_visible(True)
        first = self.app.desktop_controls
        self.app._set_desktop_controls_visible(True)
        self.assertIs(self.app.desktop_controls, first)
        self.app.controller.replace_queue([TrackInfo(self.path, duration=10)])
        first.play_pause_button.invoke()
        self.assertEqual(self.app.overlay.play_pause_button['text'], '⏸')
        self.assertEqual(self.app.controller.snapshot().status, 'playing')
        self.app.iconify()
        self.app.update()
        self.assertEqual(first.state(), 'normal')
        self.assertTrue(first.winfo_viewable())
        first.play_pause_button.invoke()
        self.assertEqual(self.app.controller.snapshot().status, 'paused')
        self.app._set_desktop_controls_visible(False)
        self.assertEqual(self.app.controller.snapshot().status, 'paused')
        close_player(self.app)
        self.assertTrue(first._closed)

    def test_custom_instances_and_pending_geometry_restore_on_restart(self):
        import json
        import offline_music_player_fixed as player_module
        self.app._set_desktop_controls_visible(True, 'controls-2')
        widget = self.app.widget_manager.get_widget('controls-2')
        widget.set_option('layout', 'Compact')
        widget.geometry('400x180+140+160')
        self.app.update()
        close_player(self.app)
        record = json.loads(self.config_path.read_text())['widgets']['instances']['controls-2']
        self.assertEqual(record['placement']['width'], 400)
        self.assertTrue(record['visible'])
        self.app = player_module.MusicPlayer()
        self.app.update()
        restored = self.app.widget_manager.get_widget('controls-2')
        self.assertIsNotNone(restored)
        self.assertEqual(restored.appearance['layout'], 'Compact')

    def test_main_menu_recovers_hidden_locked_controls(self):
        self.app._set_desktop_controls_visible(True)
        widget = self.app.desktop_controls
        widget.set_locked(True)
        self.app._set_desktop_controls_visible(False)
        self.app._reset_desktop_controls_placement()
        self.app.update()
        self.assertEqual(widget.state(), 'normal')
        self.assertTrue(widget._settings['locked'])
        placement = self.app.widget_manager.get_settings(widget.widget_id)['placement']
        self.assertAlmostEqual(placement['x_ratio'], .5, delta=.01)
        self.assertAlmostEqual(placement['y_ratio'], .5, delta=.01)
