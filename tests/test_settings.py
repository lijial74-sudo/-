import json
import tempfile
import unittest
from pathlib import Path

from dafeiyu_lite.config import AppConfig


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "settings.json"
        self.cfg = AppConfig(settings_path=self.path)

    def test_invalid_fields_are_isolated(self):
        self.path.write_text(json.dumps({
            "decision_enabled": " false ",
            "max_requests_per_hour": None,
            "max_turns": True,
            "embedding_dim": 255.5,
            "web_search_threshold": "NaN",
            "strict_tos_mode": "invalid-marker",
            "proactive_festival_hour": "17",
        }), encoding="utf-8")
        with self.assertLogs("dafeiyu_lite.config", level="WARNING") as logs:
            self.cfg.load_persisted_settings()
        self.assertNotIn("invalid-marker", str(logs.output))
        self.assertFalse(self.cfg.decision_enabled)
        self.assertTrue(self.cfg.strict_tos_mode)
        self.assertEqual(self.cfg.max_requests_per_hour, 60)
        self.assertEqual(self.cfg.max_turns, 12)
        self.assertEqual(self.cfg.embedding_dim, 768)
        self.assertEqual(self.cfg.web_search_threshold, 0.68)
        self.assertEqual(self.cfg.proactive_festival_hour, 17)

    def test_limits_match_console(self):
        self.path.write_text(json.dumps({
            "max_requests_per_hour": 999, "max_turns": -1, "episode_min_score": 2,
        }), encoding="utf-8")
        self.cfg.load_persisted_settings()
        self.assertEqual(self.cfg.max_requests_per_hour, 300)
        self.assertEqual(self.cfg.max_turns, 1)
        self.assertEqual(self.cfg.episode_min_score, 0.99)

    def test_unreadable_settings(self):
        for data in (b"[]", b"{", b"\xff"):
            with self.subTest(data=data), self.assertLogs("dafeiyu_lite.config", level="WARNING"):
                self.path.write_bytes(data)
                self.cfg.load_persisted_settings()
                self.assertEqual(self.cfg.max_requests_per_hour, 60)
