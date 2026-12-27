"""Code-RSI 实验晋级成果回归测试（锁定 6 项经盲测验证的模型自主修复与优化）。"""

from __future__ import annotations

import sys
import time
import unittest
from datetime import datetime
from email.utils import formatdate
from pathlib import Path
from zoneinfo import ZoneInfo

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from dafeiyu_lite.api_resilience import parse_retry_after  # noqa: E402
from dafeiyu_lite.context_budget import excerpt  # noqa: E402
from dafeiyu_lite.memory_cues import has_new_detail  # noqa: E402
from dafeiyu_lite.memory_graph import expand_graph_ppr, normalize_entity  # noqa: E402
from dafeiyu_lite.reminder_text import command, minutes, new_request  # noqa: E402
from dafeiyu_lite.webui import WebUIServer  # noqa: E402


class RsiPromotedFixesTests(unittest.TestCase):
    def test_t1_retry_after_non_finite_and_http_date(self) -> None:
        for bad in ("nan", "NaN", "inf", "-inf", "+Infinity", "1e309", "0", "-5", "bad-date"):
            self.assertIsNone(parse_retry_after({"Retry-After": bad}), f"bad={bad}")
        self.assertEqual(parse_retry_after({"RETRY-AFTER": "42"}), 42.0)
        self.assertEqual(parse_retry_after({"retry-after": "1"}), 5.0)
        self.assertEqual(parse_retry_after({"Retry-After": "9999"}), 1800.0)

        future_hdr = formatdate(time.time() + 120.0, usegmt=True)
        val = parse_retry_after({"Retry-After": future_hdr})
        self.assertIsNotNone(val)
        self.assertGreaterEqual(val, 100.0)
        self.assertLessEqual(val, 130.0)
        self.assertIsNone(parse_retry_after({"Retry-After": formatdate(time.time() - 60.0, usegmt=True)}))

    def test_t2_webui_parse_expires_rejects_bool_nan_inf_negative(self) -> None:
        for bad in (
            {"expires_at": "inf"},
            {"expires_at": "nan"},
            {"expires_at": float("inf")},
            {"expires_at": float("-inf")},
            {"expires_at": float("nan")},
            {"expires_at": -10},
            {"expires_at": True},
            {"expires_in_days": True},
            {"expires_in_days": False},
            {"expires_in_days": -3},
            {"expires_in_days": float("inf")},
        ):
            self.assertEqual(WebUIServer._parse_expires_arg(bad), (False, 0.0), f"bad={bad}")
        self.assertEqual(WebUIServer._parse_expires_arg({"expires_at": 0}), (True, 0.0))
        self.assertEqual(WebUIServer._parse_expires_arg({"expires_in_days": ""}), (True, 0.0))
        ok, ts = WebUIServer._parse_expires_arg({"expires_in_days": "7"})
        self.assertTrue(ok)
        self.assertGreater(ts, time.time() + 6 * 86400)

    def test_t3_excerpt_case_insensitive_and_empty_terms(self) -> None:
        text = "开头铺垫" * 30 + " 昨天把显卡换成了 RTX 9060 XT 跑分很稳 " + "结尾补充" * 30
        out = excerpt(text, {"", "RTX"}, 45)
        self.assertIn("RTX 9060", out)
        self.assertLessEqual(len(out), 45)
        self.assertLessEqual(len(excerpt("X" * 100, {""}, 20)), 20)

    def test_t4_memory_graph_optimized_equiv(self) -> None:
        self.assertEqual(normalize_entity("  RX  9060-XT  "), "rx 9060 xt")
        self.assertEqual(normalize_entity("主人"), "")
        edges = [
            (10, "拓品DX5", 0.9),
            (10, "桌面声卡", 0.6),
            (20, "桌面声卡", 0.8),
            (40, "拓品DX5", 0.0),
        ]
        res = expand_graph_ppr(
            query_entities=["拓品DX5"],
            seed_memory_ids=[10],
            edges=edges,
            exclude_ids=[10],
            damping=0.65,
            max_results=5,
        )
        score_map = dict(res)
        self.assertNotIn(10, score_map)
        self.assertIn(20, score_map)
        self.assertGreater(score_map[40], 0.0)

    def test_t6_memory_cues_sweetness_and_ice_markers(self) -> None:
        self.assertTrue(has_new_detail("我平时喝微糖奶茶", "我平时喝正常糖奶茶"))
        self.assertTrue(has_new_detail("奶茶三分糖", "奶茶七分糖"))
        self.assertTrue(has_new_detail("美式正常冰", "美式多冰"))
        self.assertTrue(has_new_detail("喜欢喝冰的", "喜欢喝温的"))
        self.assertFalse(has_new_detail("我平时喝微糖奶茶", "我平时喝微糖奶茶"))

    def test_t10_reminder_half_hour_and_mixed_zero_minute(self) -> None:
        now = datetime(2026, 12, 28, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        p1 = new_request(command("1.5小时后提醒我关火"), now)
        self.assertEqual((p1.when.hour, p1.when.minute), (11, 30))
        self.assertEqual(p1.content, "关火")
        p2 = new_request(command("明天下午3点零5分提醒我开会"), now)
        self.assertEqual((p2.when.hour, p2.when.minute), (15, 5))
        p3 = new_request(command("明早8点〇9分提醒我吃药"), now)
        self.assertEqual((p3.when.hour, p3.when.minute), (8, 9))

        self.assertEqual(minutes("0.5小时"), 30)
        self.assertEqual(minutes("2.5个小时"), 150)
        for bad in ("1.3小时", "0.0小时", "1.5分钟", "1.5天", "0小时", "1.5个半小时"):
            with self.assertRaises(ValueError, msg=f"should reject {bad}"):
                minutes(bad)
        with self.assertRaises(ValueError):
            new_request(command("明早8点零12分提醒我吃药"), now)


if __name__ == "__main__":
    unittest.main()
