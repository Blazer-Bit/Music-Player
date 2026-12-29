import gc
import json
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from overlay_placement import MonitorWorkArea
from playback_controller import PlaybackController, TrackInfo
from widget_manager import WidgetManager
from test_playback_controller import FakeMusicBackend
from tk_test_support import close_player


class DesktopMetadataTests(unittest.TestCase):
    def setUp(self):
        from desktop_metadata import DesktopMetadata
        self.widget_class = DesktopMetadata
        self.root = tk.Tk()
        self.root.withdraw()
        self.controller = PlaybackController(FakeMusicBackend())
        self.controller.start()
        self.manager = WidgetManager({})
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.manager.close()
        self.controller.close()
        self.root.destroy()
        self.root = self.manager = None
        gc.collect()

    def create(self, widget_id='desktop_metadata'):
        widget = self.widget_class(self.root, widget_id, self.manager, self.controller,
                                   lambda: self.manager.hide(widget_id))
        self.manager.register(widget_id, widget, 'desktop_metadata')
        self.manager.show(widget_id)
        self.root.update()
        return widget

    def load(self):
        tracks = [TrackInfo(Path('a.wav'), title='First', artist='Artist', album='Album'),
                  TrackInfo(Path('b.wav'), title='Second', artist='Other')]
        self.controller.replace_queue(tracks)
        self.controller.play()
        return tracks

    def text(self, widget, role='title'):
        return widget.canvas.itemcget(widget.items[role], 'text')

    def test_empty_pause_stop_and_queue_semantics(self):
        widget = self.create()
        self.assertEqual(self.text(widget), 'Nothing playing')
        self.load()
        self.assertEqual(self.text(widget), 'First')
        self.assertEqual(self.text(widget, 'artist'), 'Artist')
        self.assertEqual(self.text(widget, 'album'), 'Album')
        self.controller.toggle_pause()
        self.assertEqual(self.text(widget), 'First')
        self.controller.stop()
        self.assertEqual(self.text(widget), 'Nothing playing')
        self.assertEqual(self.text(widget, 'artist'), '')
        self.controller.replace_queue([])
        self.assertEqual(self.text(widget), 'Nothing playing')

    def test_rapid_changes_and_stale_snapshot(self):
        widget = self.create()
        self.load()
        old = self.controller.snapshot()
        for _ in range(8):
            self.controller.next()
            self.controller.previous()
        self.controller.next()
        widget._on_state(old)
        self.assertEqual(self.text(widget), 'Second')

    def test_active_queue_metadata_refresh_without_generation_change(self):
        widget = self.create()
        tracks = self.load()
        generation = self.controller.snapshot().track_generation
        tracks[0].title = 'Updated'
        self.controller.sync_queue(tracks)
        self.assertEqual(self.controller.snapshot().track_generation, generation)
        self.assertEqual(self.text(widget), 'Updated')

    def test_missing_fields_fall_back_without_unknown_album(self):
        widget = self.create()
        self.controller.replace_queue([TrackInfo(Path('Filename.wav'))])
        self.controller.play()
        self.assertEqual(self.text(widget), 'Filename')
        self.assertEqual(self.text(widget, 'artist'), 'Unknown artist')
        self.assertEqual(self.text(widget, 'album'), '')

    def test_long_text_ellipsized_without_changing_geometry(self):
        widget = self.create()
        widget.geometry('240x180+100+100')
        self.root.update()
        self.controller.replace_queue([TrackInfo(Path('a.wav'), title='Long title ' * 500,
                                                artist='Long artist ' * 500, album='Album ' * 500)])
        self.controller.play()
        for role in ('title', 'artist', 'album'):
            text = self.text(widget, role)
            self.assertTrue(text.endswith('…'))
            self.assertLessEqual(widget.fonts[role].measure(text), widget.canvas.winfo_width() - 20)
        self.assertEqual((widget.winfo_width(), widget.winfo_height()), (240, 180))

    def test_layout_changes_reuse_items_and_preserve_dimensions(self):
        widget = self.create()
        self.load()
        items = widget.canvas.find_all()
        size = (widget.winfo_width(), widget.winfo_height())
        widget.set_option('layout', 'Compact')
        self.assertEqual(self.text(widget), 'First — Artist')
        self.assertEqual(widget.canvas.itemcget(widget.items['artist'], 'state'), 'hidden')
        widget.set_option('layout', 'Minimal')
        widget.set_option('show_artist', False)
        self.assertEqual(widget.canvas.itemcget(widget.items['artist'], 'state'), 'hidden')
        widget.set_option('layout', 'Stacked')
        self.assertEqual(self.text(widget, 'album'), 'Album')
        self.assertEqual(widget.canvas.find_all(), items)
        self.assertEqual((widget.winfo_width(), widget.winfo_height()), size)
        self.assertEqual(self.controller.snapshot().status, 'playing')

    def test_unchanged_state_and_positions_do_not_redraw(self):
        widget = self.create()
        self.load()
        self.root.update()
        with patch.object(widget, '_render', wraps=widget._render) as render:
            self.controller.toggle_pause()
            self.controller.set_volume(.4)
            self.controller.set_shuffle(True)
            self.controller.seek(5)
            self.assertEqual(render.call_count, 0)
        self.assertEqual(len(self.controller._position_subscribers), 0)

    def test_hide_reopen_unregister_and_shutdown(self):
        widget = self.create()
        self.manager.show(widget.widget_id)
        self.assertEqual(len(self.controller._state_subscribers), 1)
        self.load()
        self.manager.hide(widget.widget_id)
        self.assertEqual(len(self.controller._state_subscribers), 0)
        self.assertIsNone(widget._save_job)
        self.assertIsNone(widget._render_job)
        self.controller.next()
        self.manager.show(widget.widget_id)
        self.root.update()
        self.assertEqual(self.text(widget), 'Second')
        self.manager.unregister(widget.widget_id)
        widget.close()
        self.assertTrue(widget._closed)
        self.assertEqual(len(self.controller._state_subscribers), 0)
        recreated = self.create()
        self.assertEqual(self.text(recreated), 'Second')
        self.manager.close()
        self.assertTrue(recreated._closed)

    def test_invalid_settings_and_unknown_fields_preserved(self):
        self.manager.update_settings('desktop_metadata', {'settings': {
            'layout': [], 'font_family': [], 'title_size': 'nan', 'artist_size': {},
            'album_size': -100, 'title_weight': {}, 'title_color': 'bad color',
            'artist_color': [], 'album_color': None, 'alignment': [], 'line_spacing': 'inf',
            'background_color': {}, 'background_visible': 'false', 'show_album': [],
            'show_icon': 1, 'future': {'preserve': True}}})
        widget = self.create()
        self.assertEqual(widget.appearance['layout'], 'Stacked')
        self.assertEqual(widget.appearance['font_family'], 'Segoe UI')
        self.assertEqual(widget.appearance['title_size'], 18)
        self.assertTrue(widget.appearance['show_album'])
        widget.set_option('title_color', '#abcdef')
        self.assertEqual(self.manager.get_settings(widget.widget_id)['settings']['future'], {'preserve': True})

    def test_independent_instances_and_persistence(self):
        first, second = self.create(), self.create('metadata-2')
        first.set_option('layout', 'Compact')
        second.set_option('title_size', 24)
        second.set_option('title_color', '#abcdef')
        second.set_option('show_icon', True)
        second.set_opacity(.75)
        second.set_topmost(False)
        second.set_locked(True)
        self.load()
        self.assertEqual(self.text(first), 'First — Artist')
        self.assertEqual(self.text(second), 'First')
        self.assertEqual(first.appearance['title_size'], 18)
        self.manager.unregister('metadata-2')
        restored = self.create('metadata-2')
        self.assertEqual(restored.appearance['title_color'], '#abcdef')
        self.assertAlmostEqual(float(restored.attributes('-alpha')), .75)
        self.assertFalse(restored.attributes('-topmost'))
        self.assertTrue(restored._settings['locked'])

    def test_locked_background_off_still_has_menu_and_recovery(self):
        widget = self.create()
        widget.set_option('background_visible', False)
        widget.set_locked(True)
        widget._start_drag(SimpleNamespace(x_root=100, y_root=100))
        widget._start_resize(SimpleNamespace(x_root=100, y_root=100))
        self.assertIsNone(widget._drag_origin)
        self.assertIsNone(widget._resize_origin)
        self.assertTrue(widget.menu_button.winfo_ismapped())
        self.assertTrue(widget.bind('<Button-3>'))
        self.assertEqual(widget.attributes('-transparentcolor'), '')
        widget.reset_placement()
        self.assertTrue(widget._settings['locked'])

    def test_monitor_restore_reset_and_disconnection(self):
        monitors = [MonitorWorkArea('LEFT', -1600, 0, 0, 1000),
                    MonitorWorkArea('PRIMARY', 0, 0, 1600, 1000, True)]
        with patch('desktop_metadata.monitor_work_areas', return_value=monitors):
            widget = self.create()
            widget.geometry('400x180+-1200+100')
            self.root.update()
            widget._persist_geometry()
            self.manager.unregister(widget.widget_id)
            widget = self.create()
            self.assertEqual(widget.winfo_x(), -1200)
            widget.reset_placement()
            self.assertEqual(widget.winfo_x(), -1000)
            self.manager.hide(widget.widget_id)
        with patch('desktop_metadata.monitor_work_areas', return_value=monitors[1:]):
            self.manager.show(widget.widget_id)
            self.root.update()
            widget.geometry('400x180+9000+9000')
            self.root.update()
            widget.reset_placement()
            self.assertEqual((widget.winfo_x(), widget.winfo_y()), (600, 410))

    def test_typography_alignment_spacing_and_optional_rows(self):
        widget = self.create()
        widget.geometry('700x450+100+100')
        self.root.update()
        self.load()
        for key, value in {'font_family': 'Arial', 'title_size': 24, 'artist_size': 16,
                           'album_size': 14, 'title_weight': 'normal', 'title_color': '#abcdef',
                           'artist_color': '#123456', 'album_color': '#fedcba',
                           'line_spacing': 12, 'background_color': '#345678'}.items():
            widget.set_option(key, value)
        self.assertEqual(widget.fonts['title'].cget('weight'), 'normal')
        self.assertEqual(widget.fonts['title'].cget('family'), 'Arial')
        self.assertEqual(widget.canvas.itemcget(widget.items['title'], 'fill'), '#abcdef')
        self.assertEqual(widget.canvas['bg'], '#345678')
        for alignment, anchor in (('left', 'nw'), ('center', 'n'), ('right', 'ne')):
            widget.set_option('alignment', alignment)
            self.assertEqual(widget.canvas.itemcget(widget.items['title'], 'anchor'), anchor)
        first_y = widget.canvas.coords(widget.items['title'])[1]
        next_y = widget.canvas.coords(widget.items['artist'])[1]
        self.assertGreater(next_y - first_y, widget.fonts['title'].metrics('linespace'))
        widget.set_option('show_album', False)
        self.assertEqual(widget.canvas.itemcget(widget.items['album'], 'state'), 'hidden')

    def test_dpi_scaling_and_small_work_area_clamping(self):
        with patch('desktop_metadata.window_dpi_scale', return_value=2):
            widget = self.create()
            self.assertEqual(widget.winfo_width(), 720)
            self.assertEqual(widget.fonts['title'].cget('size'), -48)
            self.manager.hide(widget.widget_id)
        tiny = [MonitorWorkArea('PRIMARY', 0, 0, 180, 90, True)]
        with patch('desktop_metadata.monitor_work_areas', return_value=tiny), \
             patch('desktop_metadata.window_dpi_scale', return_value=2):
            self.manager.show(widget.widget_id)
            self.root.update()
            self.assertLessEqual(widget.winfo_width(), 180)
            self.assertLessEqual(widget.winfo_height(), 90)
            widget.reset_placement()
            self.assertGreaterEqual(widget.winfo_x(), 0)
            self.assertGreaterEqual(widget.winfo_y(), 0)

    def test_manual_resize_and_drag_only_dedicated_regions(self):
        widget = self.create()
        event = SimpleNamespace(x_root=100, y_root=100)
        old_width = widget.winfo_width()
        widget._start_resize(event)
        widget._resize(SimpleNamespace(x_root=160, y_root=100))
        self.root.update()
        widget._end_interaction(event)
        self.assertEqual(widget.winfo_width(), old_width + 60)
        self.assertFalse(widget.canvas.bind('<B1-Motion>'))
        self.assertTrue(widget.drag_handle.bind('<B1-Motion>'))
        self.assertIsNone(widget._resize_origin)

    def test_saved_size_uses_destination_monitor_dpi(self):
        monitors = [MonitorWorkArea('LEFT', -1600, 0, 0, 1000),
                    MonitorWorkArea('PRIMARY', 0, 0, 1600, 1000, True)]
        self.manager.update_settings('desktop_metadata', {'placement': {
            'monitor': 'LEFT', 'x_ratio': .5, 'y_ratio': .5, 'width': 240, 'height': 100}})
        def dpi(window_id, **kwargs):
            widget = self.root.children.get('!desktopmetadata')
            return 1 if widget and widget.winfo_x() < 0 else 2
        with patch('desktop_metadata.monitor_work_areas', return_value=monitors), \
             patch('desktop_metadata.window_dpi_scale', side_effect=dpi):
            widget = self.create()
            self.assertEqual((widget.winfo_width(), widget.winfo_height()), (240, 100))
            self.assertEqual(widget._minimum, (140, 64))

    def test_tiny_window_prioritizes_title_over_large_icon_and_subtitles(self):
        tiny = [MonitorWorkArea('PRIMARY', 0, 0, 180, 90, True)]
        with patch('desktop_metadata.monitor_work_areas', return_value=tiny), \
             patch('desktop_metadata.window_dpi_scale', return_value=2):
            widget = self.create()
            self.load()
            for key in ('title_size', 'artist_size', 'album_size'):
                widget.set_option(key, 48)
            widget.set_option('show_icon', True)
            self.assertTrue(self.text(widget))
            self.assertEqual(widget.appearance['title_size'], 48)
            box = widget.canvas.bbox(widget.items['title'])
            self.assertGreaterEqual(box[0], 0)
            self.assertLessEqual(box[2], widget.canvas.winfo_width())

    def test_whitespace_metadata_uses_each_tracks_filename_fallback(self):
        widget = self.create()
        self.controller.replace_queue([TrackInfo(Path('a.wav'), title=' \n '),
                                       TrackInfo(Path('b.wav'), title=' \n ')])
        self.controller.play()
        self.assertEqual(self.text(widget), 'a')
        self.controller.next()
        self.assertEqual(self.text(widget), 'b')


class MetadataApplicationTests(unittest.TestCase):
    def setUp(self):
        from test_desktop_lyrics import DesktopLyricsTests
        DesktopLyricsTests.setUp(self)

    def test_all_five_widgets_coexist_and_minimized_main_does_not_hide(self):
        self.app._set_overlay_visible(True)
        self.app._set_desktop_lyrics_visible(True)
        self.app._set_desktop_artwork_visible(True)
        self.app._set_desktop_controls_visible(True)
        self.app._set_desktop_metadata_visible(True)
        widget = self.app.desktop_metadata
        self.app._set_desktop_metadata_visible(True)
        self.assertIs(widget, self.app.desktop_metadata)
        self.app.controller.replace_queue([TrackInfo(self.path, duration=10, title='Song')])
        self.app.controller.play()
        self.app.iconify()
        self.app.update()
        self.assertEqual(widget.state(), 'normal')
        self.assertEqual(widget.canvas.itemcget(widget.items['title'], 'text'), 'Song')
        self.app._set_desktop_metadata_visible(False)
        self.assertEqual(self.app.controller.snapshot().status, 'playing')
        close_player(self.app)
        self.assertTrue(widget._closed)

    def test_custom_instance_restart_flushes_pending_geometry(self):
        import offline_music_player_fixed as player_module
        self.app._set_desktop_metadata_visible(True, 'metadata-2')
        widget = self.app.widget_manager.get_widget('metadata-2')
        widget.set_option('layout', 'Minimal')
        widget.geometry('400x180+140+160')
        self.app.update()
        close_player(self.app)
        record = json.loads(self.config_path.read_text())['widgets']['instances']['metadata-2']
        self.assertEqual(record['placement']['width'], 400)
        self.assertTrue(record['visible'])
        self.app = player_module.MusicPlayer()
        self.app.update()
        restored = self.app.widget_manager.get_widget('metadata-2')
        self.assertEqual(restored.appearance['layout'], 'Minimal')
        self.assertEqual(restored.winfo_width(), 400)

    def test_main_menu_recovers_hidden_locked_metadata(self):
        self.app._set_desktop_metadata_visible(True)
        widget = self.app.desktop_metadata
        widget.set_locked(True)
        self.app._set_desktop_metadata_visible(False)
        self.app._reset_desktop_metadata_placement()
        self.app.update()
        self.assertEqual(widget.state(), 'normal')
        self.assertTrue(widget._settings['locked'])
        placement = self.app.widget_manager.get_settings(widget.widget_id)['placement']
        self.assertAlmostEqual(placement['x_ratio'], .5, delta=.01)

