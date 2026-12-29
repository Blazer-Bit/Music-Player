import unittest
import os
import tempfile
import wave
from pathlib import Path

from playback_controller import PlaybackController, PygameMusicBackend, RepeatMode, TrackInfo


class FakeMusicBackend:
    def __init__(self):
        self.started = False
        self.closed = False
        self.busy = False
        self.paused = False
        self.position_ms = 0
        self.volume = 0.0
        self.ends = 0
        self.fail_load = False
        self.fail_play = False
        self.fail_seek = False
        self.loaded = None
        self.stop_count = 0

    def start(self, volume):
        self.started = True
        self.volume = volume

    def close(self):
        self.closed = True

    def load(self, path):
        if self.fail_load:
            raise RuntimeError("load failed")
        self.loaded = path

    def play(self, *, fade_ms=0, start=0.0):
        if self.fail_play:
            raise RuntimeError("play failed")
        self.busy = True
        self.paused = False
        self.position_ms = 0

    def pause(self):
        self.paused = True
        self.busy = False

    def unpause(self):
        self.paused = False
        self.busy = True

    def stop_safely(self):
        self.stop_count += 1
        self.busy = False
        self.paused = False
        self.ends = 0

    def get_busy(self):
        return self.busy

    def get_pos(self):
        return self.position_ms

    def set_pos(self, seconds):
        if self.fail_seek:
            raise RuntimeError("seek failed")
        self.position_ms = int(seconds * 1000)

    def seek(self, seconds, paused):
        if self.fail_seek:
            raise RuntimeError("seek failed")
        self.position_ms = 0
        self.paused = paused
        self.busy = not paused

    def set_volume(self, value):
        self.volume = value

    def poll_end_events(self):
        count = self.ends
        self.ends = 0
        return count


def track(name, duration=100):
    return TrackInfo(Path(f"C:/music/{name}.mp3"), duration, name, "Artist", "Album")


class PlaybackControllerTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeMusicBackend()
        self.player = PlaybackController(self.backend, volume=0.7)
        self.player.start()
        self.a, self.b, self.c = track("A"), track("B"), track("C")

    def tearDown(self):
        self.player.close()

    def test_initial_stopped_state(self):
        state = self.player.snapshot()
        self.assertTrue(self.backend.started)
        self.assertEqual((state.status, state.current_index, state.track, state.position_s), ("stopped", -1, None, 0.0))
        self.assertEqual(state.queue, ())

    def test_replace_queue_stops_and_selects_first(self):
        self.player.replace_queue([self.a, self.b])
        state = self.player.snapshot()
        self.assertEqual((state.status, state.current_index, len(state.queue)), ("stopped", 0, 2))
        self.assertIsNone(state.track)
        self.assertEqual(state.queue[0].title, "A")

    def test_queue_snapshot_preserves_file_identity(self):
        source = TrackInfo(Path("C:/music/A.mp3"), duration=100, title="A", file_size=1234, mtime_ns=5678)
        self.player.replace_queue([source])
        self.assertEqual((self.player.snapshot().queue[0].file_size, self.player.snapshot().queue[0].mtime_ns), (1234, 5678))

    def test_sync_queue_reorders_active_track_by_path(self):
        self.player.replace_queue([self.a, self.b])
        self.player.play(1)
        self.player.sync_queue([self.b, self.a])
        state = self.player.snapshot()
        self.assertEqual((state.current_index, state.track.title, state.status), (0, "B", "playing"))

    def test_removing_active_track_stops_and_selects_neighbor(self):
        self.player.replace_queue([self.a, self.b])
        self.player.play(1)
        old_generation = self.player.snapshot().track_generation
        self.player.sync_queue([self.a])
        state = self.player.snapshot()
        self.assertEqual((state.status, state.current_index, state.track), ("stopped", 0, None))
        self.assertGreater(state.track_generation, old_generation)

    def test_play_pause_resume_and_stop(self):
        self.player.replace_queue([self.a])
        self.player.play()
        self.assertEqual(self.player.snapshot().track.title, "A")
        self.player.toggle_pause()
        self.assertEqual(self.player.snapshot().status, "paused")
        self.player.toggle_pause()
        self.assertEqual(self.player.snapshot().status, "playing")
        self.player.stop()
        self.assertEqual((self.player.snapshot().status, self.player.snapshot().track), ("stopped", None))

    def test_next_previous_wrap_and_repeat_end(self):
        self.player.replace_queue([self.a, self.b])
        self.player.play(0)
        self.player.next()
        self.assertEqual(self.player.snapshot().track.title, "B")
        self.player.next()
        self.assertEqual(self.player.snapshot().track.title, "A")
        self.player.previous()
        self.assertEqual(self.player.snapshot().track.title, "B")
        self.player.set_repeat(RepeatMode.OFF)
        self.backend.busy = False
        self.backend.ends = 1
        self.player.poll()
        self.assertEqual(self.player.snapshot().status, "stopped")

    def test_repeat_one_restarts_same_track_and_all_wraps(self):
        self.player.replace_queue([self.a, self.b])
        self.player.play(1)
        first_generation = self.player.snapshot().track_generation
        self.player.set_repeat(RepeatMode.ONE)
        self.backend.busy = False
        self.backend.ends = 1
        self.player.poll()
        self.assertEqual(self.player.snapshot().track.title, "B")
        self.assertGreater(self.player.snapshot().track_generation, first_generation)
        self.player.set_repeat(RepeatMode.ALL)
        self.backend.busy = False
        self.backend.ends = 1
        self.player.poll()
        self.assertEqual(self.player.snapshot().track.title, "A")

    def test_shuffle_next_visits_other_tracks(self):
        self.player.replace_queue([self.a, self.b, self.c])
        self.player.play(0)
        self.player.set_shuffle(True)
        self.player.next()
        self.assertIn(self.player.snapshot().track.title, ("B", "C"))

    def test_successful_seek_and_position_tick(self):
        self.player.replace_queue([self.a])
        self.player.play()
        self.assertTrue(self.player.seek(30))
        self.assertEqual(self.player.snapshot().position_s, 30.0)
        self.backend.position_ms = 2500
        self.player.poll()
        self.assertEqual(self.player.snapshot().position_s, 32.5)

    def test_failed_seek_keeps_confirmed_position_and_emits_failure(self):
        self.player.replace_queue([self.a])
        self.player.play()
        self.player.seek(10)
        failures = []
        self.player.subscribe_failures(failures.append)
        self.backend.fail_seek = True
        self.assertFalse(self.player.seek(40))
        self.assertEqual(self.player.snapshot().position_s, 10.0)
        self.assertEqual((len(failures), failures[0].command), (1, "seek"))

    def test_volume_mute_and_backup(self):
        self.player.set_volume(0.4)
        self.player.toggle_mute()
        self.assertEqual((self.player.snapshot().volume, self.backend.volume), (0.0, 0.0))
        self.assertTrue(self.player.snapshot().is_muted)
        self.player.toggle_mute()
        self.assertEqual(self.player.snapshot().volume, 0.4)
        self.assertFalse(self.player.snapshot().is_muted)
        self.player.set_volume(0)
        self.assertFalse(self.player.snapshot().is_muted)
        self.player.toggle_mute()
        self.assertEqual(self.player.snapshot().volume, 0.4)

    def test_saved_mute_state_is_distinct_from_zero_volume(self):
        restored = PlaybackController(self.backend, volume=0, muted_volume_backup=0.6, is_muted=True)
        self.assertTrue(restored.snapshot().is_muted)
        restored.toggle_mute()
        self.assertEqual(restored.snapshot().volume, 0.6)
        self.assertFalse(restored.snapshot().is_muted)
        self.player.set_volume(0)
        self.assertFalse(self.player.snapshot().is_muted)

    def test_toggle_mute_emits_one_authoritative_state(self):
        states = []
        self.player.subscribe_state(states.append)
        self.player.toggle_mute()
        self.assertEqual(len(states), 2)
        self.assertTrue(states[-1].is_muted)

    def test_state_and_position_notifications_are_separate(self):
        states, positions = [], []
        self.player.subscribe_state(states.append)
        self.player.subscribe_position(positions.append)
        self.player.replace_queue([self.a])
        self.player.play()
        state_count = len(states)
        self.backend.position_ms = 500
        self.player.poll()
        self.assertEqual(len(states), state_count)
        self.assertEqual(positions[-1].position_s, 0.5)
        self.player.set_volume(0.5)
        self.assertEqual(len(states), state_count + 1)

    def test_subscriptions_unsubscribe(self):
        states, positions, failures = [], [], []
        off_state = self.player.subscribe_state(states.append)
        off_position = self.player.subscribe_position(positions.append)
        off_failure = self.player.subscribe_failures(failures.append)
        off_state(); off_position(); off_failure()
        self.player.replace_queue([self.a])
        self.player.play()
        self.backend.position_ms = 1000
        self.player.poll()
        self.backend.fail_seek = True
        self.player.seek(5)
        self.assertEqual((len(states), positions, failures), (1, [], []))

    def test_queue_tuple_reused_until_queue_revision_changes(self):
        self.player.replace_queue([self.a])
        original = self.player.snapshot()
        self.player.set_volume(0.2)
        self.player.play()
        self.player.toggle_pause()
        unchanged = self.player.snapshot()
        self.assertIs(original.queue, unchanged.queue)
        self.assertEqual(original.queue_revision, unchanged.queue_revision)
        self.player.sync_queue([self.a, self.b])
        changed = self.player.snapshot()
        self.assertIsNot(original.queue, changed.queue)
        self.assertGreater(changed.queue_revision, original.queue_revision)

    def test_syncing_unchanged_queue_reuses_snapshot(self):
        self.player.replace_queue([self.a])
        original = self.player.snapshot()
        self.player.sync_queue([self.a])
        current = self.player.snapshot()
        self.assertEqual(current.queue_revision, original.queue_revision)
        self.assertIs(current.queue, original.queue)

    def test_track_generation_changes_only_for_track_instances(self):
        self.player.replace_queue([self.a])
        self.player.play()
        generation = self.player.snapshot().track_generation
        self.player.toggle_pause()
        self.player.seek(4)
        self.player.set_volume(0.3)
        self.assertEqual(self.player.snapshot().track_generation, generation)
        self.player.play(0)
        self.assertGreater(self.player.snapshot().track_generation, generation)

    def test_failure_notification_for_load(self):
        failures = []
        self.player.subscribe_failures(failures.append)
        self.player.replace_queue([self.a])
        self.backend.fail_load = True
        self.player.play()
        self.assertEqual((self.player.snapshot().status, len(failures), failures[0].command), ("stopped", 1, "play"))

    def test_failure_notification_for_play(self):
        failures = []
        self.player.subscribe_failures(failures.append)
        self.player.replace_queue([self.a])
        self.backend.fail_play = True
        self.assertFalse(self.player.play())
        self.assertEqual((self.player.snapshot().status, len(failures), failures[0].code), ("stopped", 1, "play_failed"))

    def test_failed_automatic_next_reports_once(self):
        failures = []
        self.player.subscribe_failures(failures.append)
        self.player.replace_queue([self.a, self.b])
        self.player.play(0)
        self.backend.fail_load = True
        self.backend.busy = False
        self.backend.ends = 1
        self.player.poll()
        self.player.poll()
        self.assertEqual(len(failures), 1)
        self.assertEqual(self.player.snapshot().status, "stopped")

    def test_close_is_idempotent_and_silent(self):
        states, positions, failures = [], [], []
        self.player.subscribe_state(states.append)
        self.player.subscribe_position(positions.append)
        self.player.subscribe_failures(failures.append)
        self.player.close()
        self.player.close()
        self.player.poll()
        self.assertTrue(self.backend.closed)
        self.assertEqual((len(states), positions, failures), (1, [], []))


class PygameBackendLifecycleTests(unittest.TestCase):
    def test_close_releases_loaded_file_on_windows(self):
        old_driver = os.environ.get("SDL_AUDIODRIVER")
        os.environ["SDL_AUDIODRIVER"] = "dummy"
        try:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "short.wav"
                with wave.open(str(path), "wb") as output:
                    output.setnchannels(1)
                    output.setsampwidth(2)
                    output.setframerate(8000)
                    output.writeframes(b"\x00\x00" * 800)
                backend = PygameMusicBackend()
                backend.start(0.5)
                backend.load(path)
                backend.play()
                backend.stop_safely()
                backend.close()
                path.unlink()
                self.assertFalse(path.exists())
        finally:
            if old_driver is None:
                os.environ.pop("SDL_AUDIODRIVER", None)
            else:
                os.environ["SDL_AUDIODRIVER"] = old_driver


if __name__ == "__main__":
    unittest.main()
