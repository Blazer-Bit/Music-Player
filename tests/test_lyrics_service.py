import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.error import URLError

from playback_controller import TrackSnapshot
from lyrics_service import LyricsService, active_line_index, fetch_lrclib, parse_lrc, retry_after_seconds


class LyricsServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "song.mp3"
        self.path.write_bytes(b"audio")
        self.cache = self.root / "cache"
        self.track = self.make_track()

    def make_track(self, **changes):
        values = dict(path=self.path, normalized_path=str(self.path).casefold(), duration=120,
                      title="Song", artist="Artist", album="Album", file_size=5, mtime_ns=123)
        values.update(changes)
        return TrackSnapshot(**values)

    def await_result(self, service, results):
        deadline = time.monotonic() + 3
        while not results and time.monotonic() < deadline:
            service.drain()
            time.sleep(.01)
        self.assertTrue(results)
        return results[-1]

    def service(self, **kwargs):
        svc = LyricsService(cache_dir=self.cache, embedded_reader=lambda _: None, **kwargs)
        self.addCleanup(svc.close)
        return svc

    def test_parallel_views_share_lookup_and_selected_result(self):
        calls = []
        svc = self.service(provider=lambda track: calls.append(track) or {
            "id": 7, "trackName": "Song", "artistName": "Artist", "duration": 120,
            "syncedLyrics": "[00:01.00] Original"})
        first, second, updates = [], [], []
        svc.subscribe_updates(lambda track, result: updates.append((track, result)))
        svc.request(self.track, first.append)
        svc.request(self.track, second.append)
        self.await_result(svc, first)
        self.assertEqual(len(second), 1)
        self.assertEqual(len(calls), 1)
        svc.select_candidate(self.track, {"id": 8, "trackName": "Song", "artistName": "Artist",
                                          "duration": 120, "syncedLyrics": "[00:02.00] Selected"},
                             lambda _: None)
        deadline = time.monotonic() + 3
        while not updates and time.monotonic() < deadline:
            svc.drain()
            time.sleep(.01)
        self.assertEqual(updates[0][1].lines[0].text, "Selected")
        third = []
        svc.request(self.track, third.append)
        self.await_result(svc, third)
        self.assertEqual(third[0].lines[0].text, "Selected")
        self.assertEqual(len(calls), 1)

    def test_lrc_parser_offsets_multiple_timestamps_and_plain_fallback(self):
        result = parse_lrc("[offset:500]\n[00:01.20][00:03.2] Hello\n[bad] World\n[00:02.00] Next")
        self.assertEqual([(line.time_s, line.text) for line in result.lines],
                         [(1.7, "Hello"), (2.5, "Next"), (3.7, "Hello")])
        self.assertIn("World", result.plain_text)

    def test_active_line_index_follows_forward_and_backward_seeks(self):
        lines = parse_lrc("[00:01.00] First\n[00:03.00] Second\n[00:05.00] Third").lines
        self.assertEqual([active_line_index(lines, position) for position in (0, 1, 4, 5, 2)],
                         [-1, 0, 1, 2, 0])

    def test_retry_after_supports_seconds_and_http_date(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("42", now), 42)
        self.assertEqual(retry_after_seconds(format_datetime(now + timedelta(seconds=30)), now), 30)
        self.assertEqual(retry_after_seconds("invalid", now), 60)

    def test_embedded_and_sidecar_precede_cache_and_provider(self):
        calls = []
        svc = LyricsService(cache_dir=self.cache, embedded_reader=lambda _: "[00:01.00] Embedded",
                            provider=lambda _: calls.append(1))
        self.addCleanup(svc.close)
        results = []
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).source, "embedded")
        self.assertEqual(calls, [])
        self.path.with_suffix(".lrc").write_text("[00:01.00] Sidecar", encoding="utf-8")
        results.clear()
        second = self.service(provider=lambda _: calls.append(1))
        second.request(self.track, results.append)
        self.assertEqual(self.await_result(second, results).source, "sidecar")

    def test_contaminated_embedded_plain_is_rejected(self):
        svc = LyricsService(cache_dir=self.cache,
                            embedded_reader=lambda _: "28 ContributorsAnother Love Song LyricsThis song has bassist Nick Oliveri singing the lead vocals.",
                            provider=lambda _: {"plainLyrics": "Clean online words", "id": 3})
        self.addCleanup(svc.close)
        results = []
        svc.request(self.track, results.append)
        result = self.await_result(svc, results)
        self.assertEqual(result.plain_text, "Clean online words")

    def test_online_synced_beats_local_plain(self):
        self.path.with_suffix(".txt").write_text("Clean local words", encoding="utf-8")
        svc = self.service(provider=lambda _: {"syncedLyrics": "[00:01.00] Timed", "id": 4})
        results = []
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).lines[0].text, "Timed")

    def test_valid_v1_cache_migrates_and_contaminated_v1_resolves_again(self):
        svc = self.service(provider=lambda _: {"plainLyrics": "Fresh words", "id": 7})
        old_path = svc._cache_path(self.track, 1)
        old_path.parent.mkdir(parents=True, exist_ok=True)
        record = {"version": 1, "source": {"path": str(self.path.resolve()), "size": 5, "mtime_ns": 123},
                  "status": "found", "provider_id": 6, "cached_at": time.time(),
                  "lines": [[1.0, "Timed old"]], "plain_text": "Timed old"}
        old_path.write_text(json.dumps(record), encoding="utf-8")
        found = []
        svc.request(self.track, found.append)
        self.assertEqual(self.await_result(svc, found).lines[0].text, "Timed old")
        self.assertFalse(old_path.exists())
        self.assertTrue(svc._cache_path(self.track).exists())
        svc._cache_path(self.track).unlink()
        record["lines"] = []
        record["plain_text"] = "28 ContributorsSong LyricsArticle text"
        old_path.write_text(json.dumps(record), encoding="utf-8")
        fresh = []
        svc.request(self.track, fresh.append)
        self.assertEqual(self.await_result(svc, fresh).plain_text, "Fresh words")
        self.assertFalse(old_path.exists())

    def test_v1_cache_with_wrong_track_identity_is_rejected(self):
        svc = self.service(provider=lambda _: {"plainLyrics": "Fresh words"})
        old_path = svc._cache_path(self.track, 1)
        old_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.write_text(json.dumps({"version": 1, "source": {"path": str(self.path.resolve()),
                                                     "size": 99, "mtime_ns": 123}, "status": "found",
                                        "provider_id": 4, "cached_at": time.time(),
                                        "lines": [[1, "Wrong file words"]], "plain_text": "Wrong file words"}), encoding="utf-8")
        results = []
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).plain_text, "Fresh words")
        self.assertFalse(old_path.exists())

    def test_v1_plain_retries_timed_lookup_after_transient_failure(self):
        responses = iter([URLError("offline"), {"syncedLyrics": "[00:01.00] Timed new", "id": 11}])
        def provider(_):
            value = next(responses)
            if isinstance(value, Exception):
                raise value
            return value
        svc = self.service(provider=provider)
        old_path = svc._cache_path(self.track, 1)
        old_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.write_text(json.dumps({"version": 1, "source": {"path": str(self.path.resolve()),
                                                     "size": 5, "mtime_ns": 123}, "status": "found",
                                        "provider_id": 4, "cached_at": time.time(),
                                        "lines": [], "plain_text": "Clean old words"}), encoding="utf-8")
        first = []
        svc.request(self.track, first.append)
        self.assertEqual(self.await_result(svc, first).plain_text, "Clean old words")
        self.assertTrue(old_path.exists())
        second = []
        svc.request(self.track, second.append)
        self.assertEqual(self.await_result(svc, second).lines[0].text, "Timed new")
        self.assertFalse(old_path.exists())

    def test_cache_reuse_invalidation_and_corruption(self):
        calls = []
        def provider(_):
            calls.append(1)
            return {"trackName": "Song", "artistName": "Artist", "albumName": "Album",
                    "duration": 120, "instrumental": False, "syncedLyrics": "[00:01.00] Online",
                    "plainLyrics": "Online", "id": 9}
        svc = self.service(provider=provider)
        results = []
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).source, "lrclib")
        cached = next(self.cache.glob("*.json"))
        self.assertEqual(json.loads(cached.read_text())["version"], 2)
        results.clear()
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).source, "cache")
        self.assertEqual(len(calls), 1)
        results.clear()
        svc.request(self.make_track(file_size=6), results.append)
        self.await_result(svc, results)
        self.assertEqual(len(calls), 2)
        cached.write_text("broken", encoding="utf-8")
        results.clear()
        svc.request(self.track, results.append)
        self.await_result(svc, results)
        self.assertEqual(len(calls), 3)

    def test_backoff_does_not_block_local_requests(self):
        from lyrics_service import ProviderRateLimited
        svc = self.service(provider=lambda _: (_ for _ in ()).throw(ProviderRateLimited("120")))
        results = []
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).status, "rate_limited")
        self.path.with_suffix(".txt").write_text("Local words", encoding="utf-8")
        results.clear()
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).source, "sidecar")

    def test_cancel_stale_results_ui_thread_and_close(self):
        gate = threading.Event()
        svc = self.service(provider=lambda _: (gate.wait(1), None)[1])
        old = []
        rid = svc.request(self.track, old.append)
        svc.cancel(rid)
        gate.set()
        current = []
        self.path.with_suffix(".txt").write_text("Local", encoding="utf-8")
        svc.request(self.track, lambda result: current.append((result, threading.get_ident())))
        self.await_result(svc, current)
        self.assertEqual(old, [])
        self.assertEqual(current[0][1], threading.get_ident())
        svc.close()
        svc.close()
        self.assertEqual(svc.request(self.track, old.append), -1)

    def test_search_again_bypasses_cache_and_local_sources(self):
        self.path.with_suffix(".txt").write_text("Local", encoding="utf-8")
        calls = []
        svc = self.service(provider=lambda _: (calls.append(1), {"trackName": "Song", "artistName": "Artist", "plainLyrics": "Online"})[1])
        results = []
        svc.search_again(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).source, "lrclib")
        self.assertEqual(len(calls), 1)

    def test_plain_lyrics_instrumental_and_malformed_synced_fallback(self):
        responses = iter([
            {"syncedLyrics": "[broken] These are words", "id": 1},
            {"plainLyrics": "Only plain words", "id": 2},
            {"instrumental": True, "id": 3},
        ])
        svc = self.service(provider=lambda _: next(responses))
        for expected_status, expected_text in (("unavailable", ""),
                                               ("found", "Only plain words"),
                                               ("instrumental", "")):
            results = []
            svc.search_again(self.track, results.append)
            result = self.await_result(svc, results)
            self.assertEqual((result.status, result.plain_text), (expected_status, expected_text))

    def test_malformed_lrc_sidecar_does_not_hide_clean_plain_sidecar(self):
        self.path.with_suffix(".lrc").write_text("[broken] Bad timestamps", encoding="utf-8")
        self.path.with_suffix(".txt").write_text("Clean plain words", encoding="utf-8")
        svc = self.service(provider=lambda _: None)
        results = []
        svc.request(self.track, results.append)
        self.assertEqual(self.await_result(svc, results).plain_text, "Clean plain words")

    def test_local_plain_survives_online_miss_without_repeated_lookup(self):
        self.path.with_suffix(".txt").write_text("Clean plain words", encoding="utf-8")
        calls = []
        svc = self.service(provider=lambda _: calls.append(1))
        for _ in range(2):
            results = []
            svc.request(self.track, results.append)
            self.assertEqual(self.await_result(svc, results).plain_text, "Clean plain words")
        self.assertEqual(len(calls), 1)

    def test_clean_local_plain_beats_online_plain_and_instrumental(self):
        self.path.with_suffix(".txt").write_text("Clean local words", encoding="utf-8")
        for index, payload in enumerate(({"plainLyrics": "Online words"}, {"instrumental": True})):
            svc = self.service(provider=lambda _, value=payload: value)
            results = []
            svc.request(self.make_track(file_size=5 + index), results.append)
            self.assertEqual(self.await_result(svc, results).plain_text, "Clean local words")

    def test_provider_search_rejects_wrong_track_and_prefers_synced_match(self):
        rows = [
            {"trackName": "Different", "artistName": "Artist", "duration": 120, "plainLyrics": "Wrong"},
            {"trackName": "Song", "artistName": "Artist", "duration": 160, "plainLyrics": "Wrong duration"},
            {"trackName": "Song", "artistName": "Artist", "duration": 120, "plainLyrics": "Plain"},
            {"trackName": "Song", "artistName": "Artist", "albumName": "Album", "duration": 120,
             "syncedLyrics": "[00:01.00] Synced"},
        ]
        with patch("lyrics_service._get_json", side_effect=[None, rows]) as get_json:
            match = fetch_lrclib(self.track)
        self.assertEqual(match, rows[-1])
        self.assertIn("track_name=Song", get_json.call_args_list[0].args[0])

    def test_candidate_search_and_selection_cache_selected_match(self):
        rows = [{"id": 8, "trackName": "Song", "artistName": "Artist", "duration": 120,
                 "syncedLyrics": "[00:02.00] Chosen", "plainLyrics": "Chosen"},
                {"id": 9, "trackName": "Wrong", "artistName": "Artist", "duration": 120,
                 "plainLyrics": "Wrong"},
                {"id": 10, "trackName": "Song", "artistName": "Artist", "duration": 120,
                 "plainLyrics": "28 ContributorsSong LyricsArticle text"}]
        svc = self.service(provider=lambda _: None)
        with patch("lyrics_service._get_json", return_value=rows):
            matches = []
            svc.search_candidates(self.track, matches.append)
            self.await_result(svc, matches)
        self.assertEqual(len(matches[0]), 1)
        results = []
        svc.select_candidate(self.track, matches[0][0], results.append)
        self.assertEqual(self.await_result(svc, results).lines[0].text, "Chosen")

    def test_unavailable_online_result_is_cached_temporarily_and_search_again_bypasses_it(self):
        calls = []
        svc = self.service(provider=lambda _: calls.append(1))
        for _ in range(2):
            results = []
            svc.request(self.track, results.append)
            self.assertEqual(self.await_result(svc, results).status, "unavailable")
        self.assertEqual(len(calls), 1)
        results = []
        svc.search_again(self.track, results.append)
        self.await_result(svc, results)
        self.assertEqual(len(calls), 2)
        cached = next(self.cache.glob("*.json"))
        raw = json.loads(cached.read_text(encoding="utf-8"))
        raw["cached_at"] = 0
        cached.write_text(json.dumps(raw), encoding="utf-8")
        results = []
        svc.request(self.track, results.append)
        self.await_result(svc, results)
        self.assertEqual(len(calls), 3)

    def test_failed_search_again_preserves_previously_cached_lyrics(self):
        responses = iter([{"plainLyrics": "Saved words", "id": 5}, None])
        svc = self.service(provider=lambda _: next(responses))
        initial = []
        svc.request(self.track, initial.append)
        self.assertEqual(self.await_result(svc, initial).plain_text, "Saved words")
        retry = []
        svc.search_again(self.track, retry.append)
        self.assertEqual(self.await_result(svc, retry).status, "unavailable")
        again = []
        svc.request(self.track, again.append)
        self.assertEqual(self.await_result(svc, again).plain_text, "Saved words")


if __name__ == "__main__":
    unittest.main()
