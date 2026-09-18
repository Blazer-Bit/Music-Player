import json
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path

from waveform_service import WaveformCancelled, WaveformService, decode_audio_peaks, decode_wav_peaks


def make_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b"\x00\x00" * 4000 + b"\xff\x7f" * 4000)


class WaveformServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "track.wav"
        make_wav(self.path)
        self.cache = Path(self.temp.name) / "cache"

    def wait_for(self, service, results):
        deadline = time.monotonic() + 4
        while not results and time.monotonic() < deadline:
            service.drain()
            time.sleep(0.01)
        self.assertTrue(results)

    def test_wav_decoder_separates_silence_from_loud_audio(self):
        peaks = decode_wav_peaks(self.path, 2)
        self.assertEqual(peaks[0], 0.0)
        self.assertGreater(peaks[1], 0.9)

    def test_decoder_stops_when_track_request_is_cancelled(self):
        with self.assertRaises(WaveformCancelled):
            decode_audio_peaks(self.path, 2, cancelled=lambda: True)

    def test_cache_survives_restart_and_is_invalidated_by_file_identity(self):
        calls = []

        def decoder(path, bins):
            calls.append(path)
            return (0.0, 0.75)

        stat = self.path.stat()
        first = WaveformService(cache_dir=self.cache, decoder=decoder, bins=2)
        results = []
        first.request(self.path, stat.st_size, stat.st_mtime_ns, results.append)
        self.wait_for(first, results)
        first.close()
        self.assertEqual(results[0], (0.0, 0.75))
        cached = json.loads(next(self.cache.glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(cached["version"], 1)
        self.assertEqual(cached["peaks"], [0.0, 0.75])

        second = WaveformService(cache_dir=self.cache, decoder=decoder, bins=2)
        self.addCleanup(second.close)
        again = []
        second.request(self.path, stat.st_size, stat.st_mtime_ns, again.append)
        self.wait_for(second, again)
        self.assertEqual(len(calls), 1)
        changed = []
        second.request(self.path, stat.st_size + 1, stat.st_mtime_ns, changed.append)
        self.wait_for(second, changed)
        self.assertEqual(len(calls), 2)

    def test_corrupt_cache_is_recomputed_and_callback_runs_on_drain_thread(self):
        stat = self.path.stat()
        service = WaveformService(cache_dir=self.cache, decoder=lambda _path, _bins: (0.3, 0.6), bins=2)
        self.addCleanup(service.close)
        results = []
        service.request(self.path, stat.st_size, stat.st_mtime_ns, lambda peaks: results.append((peaks, threading.get_ident())))
        self.wait_for(service, results)
        next(self.cache.glob("*.json")).write_text("broken", encoding="utf-8")
        service.close()

        replacement = WaveformService(cache_dir=self.cache, decoder=lambda _path, _bins: (0.4, 0.8), bins=2)
        self.addCleanup(replacement.close)
        refreshed = []
        replacement.request(self.path, stat.st_size, stat.st_mtime_ns, lambda peaks: refreshed.append((peaks, threading.get_ident())))
        self.wait_for(replacement, refreshed)
        self.assertEqual(refreshed, [((0.4, 0.8), threading.get_ident())])

    def test_cancelled_request_does_not_deliver_result(self):
        stat = self.path.stat()
        service = WaveformService(cache_dir=self.cache, decoder=lambda _path, _bins: (0.1, 0.2), bins=2)
        self.addCleanup(service.close)
        results = []
        request = service.request(self.path, stat.st_size, stat.st_mtime_ns, results.append)
        service.cancel(request)
        for _ in range(20):
            service.drain()
            time.sleep(0.01)
        self.assertEqual(results, [])


if __name__ == "__main__":
    unittest.main()
