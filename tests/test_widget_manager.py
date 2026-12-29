import json
import unittest

from overlay_placement import MonitorWorkArea, Rect, restore_rect, save_layout
from widget_manager import OVERLAY_ID, WidgetManager


class FakeWidget:
    def __init__(self, fail_close=False):
        self.calls = []
        self.fail_close = fail_close

    def show(self):
        self.calls.append("show")

    def hide(self):
        self.calls.append("hide")

    def close(self):
        self.calls.append("close")
        if self.fail_close:
            raise RuntimeError("close failed")


class WidgetConfigurationTests(unittest.TestCase):
    def test_no_widget_data_uses_safe_defaults(self):
        manager = WidgetManager({})
        settings = manager.get_settings(OVERLAY_ID)
        self.assertEqual(settings["type"], "desktop_overlay")
        self.assertFalse(settings["visible"])
        self.assertEqual(settings["scale"], 1)
        self.assertEqual(settings["opacity"], 1)
        self.assertTrue(settings["topmost"])
        self.assertFalse(settings["locked"])

    def test_migration_preserves_layout_and_unknown_fields_and_is_idempotent(self):
        layout = {"version": 1, "monitor": "LEFT", "x_ratio": .25, "y_ratio": .75,
                  "scale": 1.25, "opacity": .8, "topmost": False, "locked": True,
                  "collapsed": True, "waveform_visible": True, "lyrics_visible": True,
                  "header_order": ["metadata", "art"], "lower_order": ["lyrics", "waveform"],
                  "future_option": {"color": "red"}}
        original = {"overlay_layout": layout, "overlay_visible": True}
        manager = WidgetManager(original)
        restored = manager.overlay_layout()
        for key, value in layout.items():
            self.assertEqual(restored[key], value)
        self.assertTrue(manager.get_settings(OVERLAY_ID)["visible"])
        exported = manager.export_config()
        second = WidgetManager({**original, "widgets": json.loads(json.dumps(exported))})
        self.assertEqual(second.export_config(), exported)
        manager.update_overlay_layout({"scale": 1.5})
        self.assertEqual(manager.overlay_layout()["future_option"], {"color": "red"})
        self.assertEqual(original["overlay_layout"], layout)

    def test_new_schema_takes_precedence_over_legacy(self):
        manager = WidgetManager({"overlay_visible": True, "overlay_layout": {"scale": 1.5},
                                 "widgets": {"version": 1, "instances": {
                                     OVERLAY_ID: {"visible": False, "scale": .75}}}})
        self.assertFalse(manager.get_settings(OVERLAY_ID)["visible"])
        self.assertEqual(manager.overlay_layout()["scale"], .75)

    def test_malformed_settings_and_containers_are_safe(self):
        for widgets in (None, [], "invalid", {"instances": []}, {"instances": {OVERLAY_ID: []}}):
            self.assertEqual(WidgetManager({"widgets": widgets}).get_settings(OVERLAY_ID)["scale"], 1)
        manager = WidgetManager({"widgets": {"instances": {OVERLAY_ID: {
            "scale": "nan", "opacity": [], "visible": "false", "locked": "true",
            "placement": {"x_ratio": float("inf"), "y_ratio": "bad", "width": -3},
            "settings": []}}}})
        settings = manager.get_settings(OVERLAY_ID)
        self.assertFalse(settings["visible"])
        self.assertFalse(settings["locked"])
        self.assertEqual(settings["opacity"], 1)
        self.assertIsNone(settings["placement"]["x_ratio"])
        self.assertIsNone(settings["placement"]["width"])

    def test_specific_and_unknown_settings_survive_round_trip(self):
        manager = WidgetManager({"widgets": {"version": 1, "future": {"keep": True}}})
        manager.update_settings("lyrics-2", {"type": "lyrics", "future": 42,
                                               "settings": {"font": "Segoe UI", "options": [1, 2]}})
        copy = manager.get_settings("lyrics-2")
        copy["settings"]["options"].append(3)
        manager.update_settings("lyrics-2", {"settings": {"color": "blue"}})
        restored = WidgetManager({"widgets": json.loads(json.dumps(manager.export_config()))})
        self.assertEqual(restored.get_settings("lyrics-2")["settings"],
                         {"font": "Segoe UI", "options": [1, 2], "color": "blue"})
        self.assertEqual(restored.get_settings("lyrics-2")["future"], 42)
        self.assertEqual(restored.export_config()["future"], {"keep": True})

    def test_independent_positions_negative_monitor_and_missing_monitor(self):
        primary = MonitorWorkArea("PRIMARY", 0, 0, 1920, 1040, True)
        left = MonitorWorkArea("LEFT", -1280, 0, 0, 1024)
        manager = WidgetManager({})
        for name, rect, monitor in (("one", Rect(-1200, 100, 300, 100), left),
                                    ("two", Rect(700, 500, 200, 150), primary)):
            manager.update_settings(name, {"placement": save_layout(rect, monitor, scale=1)})
            saved = manager.get_settings(name)["placement"]
            self.assertEqual(restore_rect(saved, [primary, left], width=rect.width, height=rect.height), rect)
        recovered = restore_rect(manager.get_settings("one")["placement"], [primary], width=300, height=100)
        self.assertGreaterEqual(recovered.x, 0)
        self.assertLessEqual(recovered.x + recovered.width, primary.right)
        bad = restore_rect({"x_ratio": "oops", "y_ratio": float("nan")}, [left], width=300, height=100)
        self.assertGreaterEqual(bad.x, left.left)
        self.assertLessEqual(bad.x + bad.width, left.right)


class WidgetLifecycleTests(unittest.TestCase):
    def test_register_retrieve_and_duplicate_id(self):
        manager = WidgetManager({})
        widget = FakeWidget()
        manager.register("one", widget, "artwork")
        self.assertIs(manager.get_widget("one"), widget)
        self.assertEqual(manager.get_settings("one")["type"], "artwork")
        with self.assertRaises(ValueError):
            manager.register("one", FakeWidget())
        self.assertIs(manager.get_widget("one"), widget)

    def test_show_hide_unregister_and_recreate(self):
        manager = WidgetManager({})
        widget = FakeWidget()
        manager.register("one", widget)
        manager.show("one")
        self.assertTrue(manager.get_settings("one")["visible"])
        manager.hide("one")
        self.assertFalse(manager.get_settings("one")["visible"])
        manager.unregister("one")
        manager.unregister("one")
        self.assertIsNone(manager.get_widget("one"))
        self.assertEqual(widget.calls, ["show", "hide", "close"])
        manager.register("one", FakeWidget())

    def test_shutdown_closes_all_once_and_preserves_visibility_even_on_failure(self):
        manager = WidgetManager({})
        first, second = FakeWidget(True), FakeWidget()
        manager.register("one", first)
        manager.register("two", second)
        manager.show("two")
        with self.assertLogs(level="ERROR"):
            manager.close()
        manager.close()
        self.assertEqual(first.calls, ["close"])
        self.assertEqual(second.calls, ["show", "close"])
        self.assertTrue(manager.get_settings("two")["visible"])
        self.assertIsNone(manager.get_widget("two"))
        with self.assertRaises(RuntimeError):
            manager.register("three", FakeWidget())

    def test_unchanged_updates_do_not_schedule_repeated_saves(self):
        changes = []
        manager = WidgetManager({}, lambda: changes.append(True))
        settings = manager.get_settings(OVERLAY_ID)
        manager.update_settings(OVERLAY_ID, settings)
        manager.update_settings(OVERLAY_ID, settings)
        self.assertEqual(changes, [])
