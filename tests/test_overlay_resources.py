import io
import time
import unittest
from pathlib import Path

from PIL import Image

from overlay_resources import ArtworkService


def png_bytes(color):
    output = io.BytesIO()
    Image.new("RGB", (400, 200), color).save(output, "PNG")
    return output.getvalue()


class ArtworkServiceTests(unittest.TestCase):
    def wait_for(self, service, results, count=1):
        deadline = time.monotonic() + 3
        while len(results) < count and time.monotonic() < deadline:
            service.drain()
            time.sleep(0.01)
        self.assertEqual(len(results), count)

    def test_prepares_requested_size_and_reuses_source_across_views(self):
        calls = []
        def extract(path):
            calls.append(path)
            return png_bytes("red")
        service = ArtworkService(extract=extract)
        self.addCleanup(service.close)
        path = Path("C:/music/song.mp3")
        first, second = [], []
        service.request(path, 10, 20, 300, first.append)
        self.wait_for(service, first)
        service.request(path, 10, 20, 80, second.append)
        self.wait_for(service, second)
        self.assertEqual(calls, [path])
        self.assertEqual(Image.open(io.BytesIO(first[0])).size, (300, 150))
        self.assertEqual(Image.open(io.BytesIO(second[0])).size, (80, 40))

    def test_cancelled_request_never_calls_view(self):
        service = ArtworkService(extract=lambda path: png_bytes("blue"))
        self.addCleanup(service.close)
        results = []
        request = service.request(Path("C:/music/a.mp3"), 1, 1, 80, results.append)
        service.cancel(request)
        for _ in range(30):
            service.drain()
            time.sleep(0.01)
        self.assertEqual(results, [])

    def test_new_file_identity_invalidates_cached_art(self):
        calls = []
        def extract(path):
            calls.append(path)
            return png_bytes("green")
        service = ArtworkService(extract=extract)
        self.addCleanup(service.close)
        path = Path("C:/music/a.mp3")
        results = []
        service.request(path, 1, 1, 80, results.append)
        self.wait_for(service, results)
        service.request(path, 2, 2, 80, results.append)
        self.wait_for(service, results, 2)
        self.assertEqual(len(calls), 2)

    def test_lru_bound_evicts_old_art(self):
        calls = []
        def extract(path):
            calls.append(path)
            return png_bytes("purple")
        service = ArtworkService(extract=extract, max_entries=2)
        self.addCleanup(service.close)
        results = []
        a, b = Path("C:/music/a.mp3"), Path("C:/music/b.mp3")
        service.request(a, 1, 1, 80, results.append)
        self.wait_for(service, results)
        service.request(b, 1, 1, 80, results.append)
        self.wait_for(service, results, 2)
        service.request(a, 1, 1, 80, results.append)
        self.wait_for(service, results, 3)
        self.assertEqual(calls, [a, b, a])

    def test_missing_art_returns_none_and_close_suppresses_delivery(self):
        calls = []
        def extract(path):
            calls.append(path)
            return None
        service = ArtworkService(extract=extract)
        results = []
        path = Path("C:/music/a.mp3")
        service.request(path, 1, 1, 80, results.append)
        self.wait_for(service, results)
        self.assertEqual(results, [None])
        service.request(path, 1, 1, 80, results.append)
        self.wait_for(service, results, 2)
        self.assertEqual(calls, [path])
        service.request(Path("C:/music/b.mp3"), 1, 1, 80, results.append)
        service.close()
        service.drain()
        self.assertEqual(results, [None, None])


if __name__ == "__main__":
    unittest.main()
