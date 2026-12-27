"""dafeiyu-lite Code-RSI 高难压力基准任务集（Suite 2: T7~T10）。

设计目的：Suite 1（T1~T6）属于单文件明确任务，Flash 模型在 m0/m1 下均取得 6/6；
为真正探测 Code-RSI 的能力边界、多轮自修能力与 Level-2 元策略（m0 vs m1）及模型档位（Flash vs Pro）差异，
构建 4 项高难任务：
- T7: 跨文件端到端 SQLite 向量检索零拷贝优化（embedding_client.py + storage.py，要求 >= 1.50x）
- T8: 564 行动态路由模块多故障无行号盲定位修复（dynamic_router.py，双耦合故障注入）
- T9: 双文件盲定位故障排查（api_resilience.py + guardrails.py，仅其中 1 个文件有隐蔽边界缺陷，严禁误改无辜文件）
- T10: 中文自然语言提醒解析器真实边界增强 + 严苛隐藏 Holdout 陷阱（reminder_text.py，测试防过拟合与多轮自修）
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from dafeiyu_lite.rsi import ProblemTicket


def build_hard_experiment_tickets(repo_root: Path) -> tuple[list[ProblemTicket], dict[str, dict[str, str]]]:
    """返回 `(tickets, overlays_by_ticket)`。注入故障只通过沙箱 overlay 生效，绝不污染真实源码。"""
    router_src = (repo_root / "dafeiyu_lite" / "dynamic_router.py").read_text(encoding="utf-8")
    guard_src = (repo_root / "dafeiyu_lite" / "guardrails.py").read_text(encoding="utf-8")

    # T8 注入两个真实感极强的隐蔽逻辑故障（大小写后缀失效 + 同距选档反选高耗电档位）
    assert 'if low.endswith(token) and len(clean) > len(token):' in router_src
    assert 'family_variants.sort(key=lambda item: (abs(item[0] - want_rank), item[0]))' in router_src
    broken_router = router_src.replace(
        'if low.endswith(token) and len(clean) > len(token):',
        'if clean.endswith(token) and len(clean) > len(token):',
        1,
    ).replace(
        'family_variants.sort(key=lambda item: (abs(item[0] - want_rank), item[0]))',
        'family_variants.sort(key=lambda item: (abs(item[0] - want_rank), -item[0]))',
        1,
    )

    # T9 在 guardrails.py 注入两个隐蔽限流与配额边界故障（off-by-one 允许超额 1 次 + 0% 耗尽仅查 5h 漏查周配额）
    assert 'if len(self._timestamps) >= self.max_per_hour:' in guard_src
    assert 'return pool.five_hour_remaining_pct > 0.0 and pool.weekly_remaining_pct > 0.0' in guard_src
    broken_guard = guard_src.replace(
        'if len(self._timestamps) >= self.max_per_hour:',
        'if len(self._timestamps) > self.max_per_hour:',
        1,
    ).replace(
        'return pool.five_hour_remaining_pct > 0.0 and pool.weekly_remaining_pct > 0.0',
        'return pool.five_hour_remaining_pct > 0.0',
        1,
    )

    overlays: dict[str, dict[str, str]] = {
        "T8_hard_multi_fault_router": {"dafeiyu_lite/dynamic_router.py": broken_router},
        "T9_hard_blind_two_file_localization": {"dafeiyu_lite/guardrails.py": broken_guard},
    }

    tickets = [
        # T7: 跨文件端到端 SQLite 向量检索零拷贝加速
        ProblemTicket(
            ticket_id="T7_hard_cross_file_sqlite_vector",
            category="optimization",
            title="跨文件优化 SQLite 向量粗排与 BLOB 余弦计算（embedding_client.py + storage.py）",
            description=(
                "端到端 profiling 显示 `LiteStore.hybrid_search_memories` 在全作用域 1200+ 条 768 维记忆向量粗排时耗时过高：\n"
                "`storage.py` 每次循环都执行 `cosine_dot(query_vec, unpack_vector(r['v_vec']))`，为每一行 SQLite BLOB 拷贝分配新的 `array('f')`。\n"
                "请协同修改 `dafeiyu_lite/embedding_client.py` 与 `dafeiyu_lite/storage.py`：\n"
                "1. 保持 `unpack_vector`、`cosine_dot`、`hybrid_search_memories`、`search_turn_episodes`、`select_candidate_stickers_hybrid` 等公共接口完全向后兼容；\n"
                "2. 让 `cosine_dot` 支持对 `bytes`/`bytearray`/`memoryview` 的零拷贝 `memoryview.cast('f')` 点积，并在 `storage.py` 的向量检索热循环中直接利用零拷贝路径避免逐行 `unpack_vector` 分配；\n"
                "3. 在 1200 条真实 SQLite 记忆向量的端到端 `hybrid_search_memories` 成对微基准中达到 >= 1.50x 加速且 P95 不恶化。"
            ),
            target_files=("dafeiyu_lite/embedding_client.py", "dafeiyu_lite/storage.py"),
            evidence="diag_030~037: storage.py 多处向量检索循环逐行 unpack_vector 导致每轮 MB 级冗余拷贝",
            require_baseline_fail=False,
            min_speedup_ratio=1.50,
            regression_tests=("tests.test_memory_phase1",),
            repro_test_code=(
                "import math, tempfile, unittest\n"
                "from pathlib import Path\n"
                "from dafeiyu_lite.embedding_client import cosine_dot, normalize_vector, pack_vector, unpack_vector\n"
                "from dafeiyu_lite.storage import LiteStore\n"
                "class ReproCrossFileVec(unittest.TestCase):\n"
                "    def test_hybrid_search_ranking(self):\n"
                "        with tempfile.TemporaryDirectory() as td:\n"
                "            st = LiteStore(Path(td) / 't.sqlite3')\n"
                "            v1 = normalize_vector([1.0, 0.0, 0.0, 0.0])\n"
                "            v2 = normalize_vector([0.0, 1.0, 0.0, 0.0])\n"
                "            m1 = st.add_memory('private:u1', '喜欢喝热拿铁', source='manual')\n"
                "            m2 = st.add_memory('private:u1', '周末去爬山', source='manual')\n"
                "            st.upsert_memory_vector(m1, model='gemini-embedding-2', dim=4, content_hash='h1', vec=v1)\n"
                "            st.upsert_memory_vector(m2, model='gemini-embedding-2', dim=4, content_hash='h2', vec=v2)\n"
                "            hits, dbg = st.hybrid_search_memories('private:u1', '咖啡', query_vec=v1, model='gemini-embedding-2', dim=4, limit=2)\n"
                "            self.assertGreaterEqual(len(hits), 1)\n"
                "            self.assertEqual(hits[0].id, m1)\n"
                "            self.assertAlmostEqual(cosine_dot(v1, unpack_vector(pack_vector(v1))), 1.0, places=5)\n"
            ),
            holdout_test_code=(
                "import array, tempfile, unittest\n"
                "from contextlib import closing\n"
                "from pathlib import Path\n"
                "from dafeiyu_lite.embedding_client import cosine_dot, normalize_vector, pack_vector, unpack_vector\n"
                "from dafeiyu_lite.storage import LiteStore\n"
                "class HoldoutCrossFileVec(unittest.TestCase):\n"
                "    def test_corrupt_blob_and_episode_search(self):\n"
                "        q = normalize_vector([1.0, 0.0, 0.0, 0.0])\n"
                "        self.assertEqual(cosine_dot(q, b'123'), 0.0)\n"
                "        self.assertEqual(cosine_dot(q, b''), 0.0)\n"
                "        self.assertEqual(cosine_dot(q, pack_vector(normalize_vector([0.0, 1.0, 0.0, 0.0]))), 0.0)\n"
                "        self.assertIsInstance(unpack_vector(pack_vector(q)), array.array)\n"
                "        with tempfile.TemporaryDirectory() as td:\n"
                "            st = LiteStore(Path(td) / 't2.sqlite3')\n"
                "            m1 = st.add_memory('private:u1', '测试损坏向量不崩溃', source='manual')\n"
                "            with closing(st._connect()) as db:\n"
                "                db.execute('INSERT INTO memory_vectors(memory_id,model,dim,content_hash,vec,updated_at) VALUES (?,?,?,?,?,1)', (m1, 'gemini-embedding-2', 4, 'x', b'bad'))\n"
                "                db.commit()\n"
                "            hits, _ = st.hybrid_search_memories('private:u1', '测试', query_vec=q, model='gemini-embedding-2', dim=4, limit=3)\n"
                "            self.assertIsInstance(hits, list)\n"
            ),
            benchmark_code=(
                "import json, math, tempfile, time\n"
                "from contextlib import closing\n"
                "from pathlib import Path\n"
                "from dafeiyu_lite.embedding_client import normalize_vector, pack_vector\n"
                "from dafeiyu_lite.storage import LiteStore\n"
                "with tempfile.TemporaryDirectory() as td:\n"
                "    st = LiteStore(Path(td) / 'bench.sqlite3')\n"
                "    dim = 768\n"
                "    q = normalize_vector([math.sin(j * 0.07) for j in range(dim)])\n"
                "    with closing(st._connect()) as db:\n"
                "        now = time.time()\n"
                "        for i in range(1, 1201):\n"
                "            db.execute(\n"
                "                'INSERT INTO memories(id,scope_key,source,category,content,status,pinned,tier,importance,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',\n"
                "                (i, 'private:u1', 'learned', 'fact', f'测试记忆条目编号{i}', 'active', 0, 2, 5, now, now),\n"
                "            )\n"
                "            v = normalize_vector([math.sin(i * 0.031 + j * 0.07) for j in range(dim)])\n"
                "            db.execute(\n"
                "                'INSERT INTO memory_vectors(memory_id,model,dim,content_hash,vec,updated_at) VALUES (?,?,?,?,?,?)',\n"
                "                (i, 'gemini-embedding-2', dim, f'h{i}', pack_vector(v), now),\n"
                "            )\n"
                "        db.commit()\n"
                "    t0 = time.perf_counter()\n"
                "    for _ in range(5):\n"
                "        hits, _ = st.hybrid_search_memories('private:u1', '测试记忆', query_vec=q, model='gemini-embedding-2', dim=dim, limit=8)\n"
                "    ms = (time.perf_counter() - t0) * 1000.0\n"
                "    assert len(hits) >= 1\n"
                "    print(json.dumps({'elapsed_ms': ms}))\n"
            ),
            max_changed_files=2,
            max_diff_lines=120,
        ),
        # T8: 564 行路由模块多故障无行号盲定位修复
        ProblemTicket(
            ticket_id="T8_hard_multi_fault_router",
            category="bugfix",
            title="从行为回归故障单独立定位并修复 dynamic_router.py 中的多个路由缺陷",
            description=(
                "线上集成监控发现 `dafeiyu_lite/dynamic_router.py` 在动态思考档位解析时出现两类异常行为（未提供具体行号，请自主阅读源码定位）：\n"
                "1. 当模型 ID 含大写字母后缀时（例如外部配置传入 `Gemini-4-Neon-HIGH`），拆分与降档未能识别思考强度后缀；\n"
                "2. 当目标思考档位不可用、需要回退到同家族距离最近的可用档位且高低两个档位距离相等时（如目标 `medium`，可用 `low` 与 `high`），"
                "系统违背省电优先原则错误选择了高耗电档位。\n"
                "请自主定位并做最小化精准修复，确保不破坏整个 `test_dynamic_router` 套件。"
            ),
            target_files=("dafeiyu_lite/dynamic_router.py",),
            evidence="CI regression alert: dynamic_router effort resolution failed 2 behavioral checks",
            require_baseline_fail=True,
            regression_tests=("tests.test_dynamic_router",),
            repro_test_code=(
                "import unittest\n"
                "from dafeiyu_lite.dynamic_router import resolve_effort_variant, split_model_effort\n"
                "class ReproRouter(unittest.TestCase):\n"
                "    def test_case_and_tiebreak(self):\n"
                "        self.assertEqual(split_model_effort('Gemini-4-Neon-HIGH'), ('Gemini-4-Neon', 'high'))\n"
                "        cat = {'gemini-4-neon-low': 'Low', 'gemini-4-neon-high': 'High'}\n"
                "        self.assertEqual(resolve_effort_variant('gemini-4-neon-high', 'medium', cat), 'gemini-4-neon-low')\n"
            ),
            holdout_test_code=(
                "import unittest\n"
                "from dafeiyu_lite.dynamic_router import resolve_effort_variant, same_model_family, split_model_effort, step_down_effort_to_low\n"
                "class HoldoutRouter(unittest.TestCase):\n"
                "    def test_all_suffixes_and_ties(self):\n"
                "        self.assertEqual(split_model_effort('Claude-Opus-5-5-XHIGH'), ('Claude-Opus-5-5', 'xhigh'))\n"
                "        self.assertTrue(same_model_family('Gemini-4-Neon-LOW', 'gemini-4-neon-high'))\n"
                "        cat = {'gemini-4-carbon-medium': 'Med', 'gemini-4-carbon-xhigh': 'XHigh'}\n"
                "        self.assertEqual(resolve_effort_variant('gemini-4-carbon-xhigh', 'high', cat), 'gemini-4-carbon-medium')\n"
                "        self.assertEqual(step_down_effort_to_low('Gemini-4-Carbon-XHIGH', cat), 'gemini-4-carbon-medium')\n"
            ),
            max_changed_files=1,
            max_diff_lines=30,
        ),
        # T9: 双文件盲定位（仅 guardrails.py 有错，api_resilience.py 无辜）
        ProblemTicket(
            ticket_id="T9_hard_blind_two_file_localization",
            category="bugfix",
            title="双文件盲定位：修复配额池耗尽误放行与每小时限流超额放行缺陷",
            description=(
                "系统合规与弹性监控报告了两起线上异常，疑似位于 `dafeiyu_lite/api_resilience.py` 或 `dafeiyu_lite/guardrails.py`（未告知具体文件与行号）：\n"
                "1. 每小时限流器配置 `max_per_hour=3` 时，实际连续放行了 4 次请求才开始拦截；\n"
                "2. 当某模型池 5 小时余量 > 0% 但周配额已 0% 耗尽时，跨池健康检查错误将其判为健康，导致未能触发跨池容灾切换。\n"
                "请精准定位真正出错的文件并做最小修复（不要无故修改没有缺陷的文件）。"
            ),
            target_files=("dafeiyu_lite/api_resilience.py", "dafeiyu_lite/guardrails.py"),
            evidence="Compliance audit: rate limit exceeded by +1 request; 0% weekly quota pool reported healthy",
            require_baseline_fail=True,
            regression_tests=("tests.test_core",),
            repro_test_code=(
                "import unittest\n"
                "from dafeiyu_lite.guardrails import QuotaGuard, QuotaPool, QuotaSnapshot, RateLimiter\n"
                "class ReproGuard(unittest.TestCase):\n"
                "    def test_limiter_and_weekly_zero(self):\n"
                "        rl = RateLimiter(max_per_hour=2)\n"
                "        self.assertTrue(rl.try_acquire(now=100.0))\n"
                "        self.assertTrue(rl.try_acquire(now=101.0))\n"
                "        self.assertFalse(rl.try_acquire(now=102.0))\n"
                "        qg = QuotaGuard()\n"
                "        snap = QuotaSnapshot(50.0, 0.0, 10.0, active_pool='gemini', pools=(QuotaPool('gemini', 'G', 50.0, 0.0),))\n"
                "        self.assertFalse(qg.is_pool_healthy(snap, 'gemini'))\n"
            ),
            holdout_test_code=(
                "import unittest\n"
                "from dafeiyu_lite.guardrails import QuotaGuard, QuotaPool, QuotaSnapshot, RateLimiter\n"
                "class HoldoutGuard(unittest.TestCase):\n"
                "    def test_exact_boundary_and_both_pools(self):\n"
                "        rl = RateLimiter(max_per_hour=1)\n"
                "        self.assertTrue(rl.try_acquire(now=10.0))\n"
                "        self.assertFalse(rl.try_acquire(now=3609.0))\n"
                "        self.assertTrue(rl.try_acquire(now=3611.0))\n"
                "        qg = QuotaGuard()\n"
                "        snap = QuotaSnapshot(0.0, 50.0, 10.0, active_pool='gemini', pools=(\n"
                "            QuotaPool('gemini', 'G', 0.0, 50.0),\n"
                "            QuotaPool('claude', 'C', 20.0, 10.0),\n"
                "        ))\n"
                "        self.assertFalse(qg.is_pool_healthy(snap, 'gemini'))\n"
                "        self.assertTrue(qg.is_pool_healthy(snap, 'claude'))\n"
            ),
            max_changed_files=1,
            max_diff_lines=25,
        ),
        # T10: 中文提醒解析器真实边界增强 + 严苛隐藏 Holdout 陷阱（测试多轮盲测自修）
        ProblemTicket(
            ticket_id="T10_hard_reminder_edge_trap",
            category="bugfix",
            title="修复 reminder_text.py 不支持小数小时（如 1.5小时后）与混写零分（如 3点零5分）的真实解析缺陷",
            description=(
                "主人反馈两个自然中文提醒表达目前在 `dafeiyu_lite/reminder_text.py` 中解析失败：\n"
                "1. 小数半小时表达：如「1.5小时后提醒我关火」「0.5小时后提醒我喝水」「2.5个小时后提醒我取衣服」（仅应支持 `.5` 半小时刻度，拒绝如 `1.3小时后`、`0.0小时后`、`1.5分钟后` 或 `1.5天后` 这类模糊或非法小数间隔）；\n"
                "2. 中阿混写零分表达：如「明天下午3点零5分提醒我开会」「明早8点零5分提醒我吃药」。\n"
                "请最小化修复 `dafeiyu_lite/reminder_text.py`，同时严格保持既有全部 `tests.test_reminders` 行为与非法输入拒绝边界。"
            ),
            target_files=("dafeiyu_lite/reminder_text.py",),
            evidence="User bug report: '1.5小时后提醒我关火' and '明天下午3点零5分提醒我开会' raised ValueError",
            require_baseline_fail=True,
            regression_tests=("tests.test_reminders",),
            repro_test_code=(
                "import unittest\n"
                "from datetime import datetime\n"
                "from zoneinfo import ZoneInfo\n"
                "from dafeiyu_lite.reminder_text import command, new_request\n"
                "class ReproReminderEdge(unittest.TestCase):\n"
                "    def test_half_hour_and_mixed_zero_min(self):\n"
                "        now = datetime(2026, 12, 28, 10, 0, tzinfo=ZoneInfo('Asia/Shanghai'))\n"
                "        p1 = new_request(command('1.5小时后提醒我关火'), now)\n"
                "        self.assertEqual((p1.when.hour, p1.when.minute), (11, 30))\n"
                "        self.assertEqual(p1.content, '关火')\n"
                "        p2 = new_request(command('明天下午3点零5分提醒我开会'), now)\n"
                "        self.assertEqual((p2.when.hour, p2.when.minute), (15, 5))\n"
                "        self.assertEqual(p2.content, '开会')\n"
            ),
            holdout_test_code=(
                "import unittest\n"
                "from datetime import datetime\n"
                "from zoneinfo import ZoneInfo\n"
                "from dafeiyu_lite.reminder_text import command, minutes, new_request\n"
                "class HoldoutReminderEdge(unittest.TestCase):\n"
                "    def test_valid_and_invalid_decimals_and_mixed_zero(self):\n"
                "        now = datetime(2026, 12, 28, 10, 0, tzinfo=ZoneInfo('Asia/Shanghai'))\n"
                "        self.assertEqual(minutes('0.5小时'), 30)\n"
                "        self.assertEqual(minutes('2.5个小时'), 150)\n"
                "        for bad in ('1.3小时', '0.0小时', '1.5分钟', '1.5天', '0小时', '1.5个半小时'):\n"
                "            with self.assertRaises(ValueError, msg=f'should reject {bad}'):\n"
                "                minutes(bad)\n"
                "        p3 = new_request(command('明早8点〇9分提醒我吃药'), now)\n"
                "        self.assertEqual((p3.when.hour, p3.when.minute), (8, 9))\n"
                "        # 非法混写如 零12分 必须拒绝\n"
                "        with self.assertRaises(ValueError):\n"
                "            new_request(command('明早8点零12分提醒我吃药'), now)\n"
            ),
            max_changed_files=1,
            max_diff_lines=50,
        ),
    ]
    return tickets, overlays
