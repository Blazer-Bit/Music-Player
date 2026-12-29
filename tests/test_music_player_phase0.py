import json
import gc
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import offline_music_player_fixed as player_module
from playback_controller import RepeatMode
from tk_test_support import close_player


@unittest.skipUnless(sys.platform == "win32", "Phase 0 desktop integration uses Windows Tk")
class MainWindowPlaybackIntegrationTests(unittest.TestCase):
    def test_controller_shuffle_and_repeat_changes_are_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            with patch.dict(os.environ, {"SDL_AUDIODRIVER": "dummy"}), patch.object(player_module, "CONFIG_PATH", config_path), patch.object(player_module, "LEGACY_CONFIG_PATH", Path(directory) / "legacy.json"):
                app = player_module.MusicPlayer()
                try:
                    time.sleep(1.1)
                    app.update()
                    app.controller.set_shuffle(True)
                    app.controller.set_repeat(RepeatMode.ONE)
                    time.sleep(0.8)
                    app.update()
                    saved = json.loads(config_path.read_text(encoding="utf-8"))
                    self.assertTrue(saved["shuffle_enabled"])
                    self.assertEqual(saved["repeat_mode"], RepeatMode.ONE)
                finally:
                    close_player(app)
                    del app
                    gc.collect()
