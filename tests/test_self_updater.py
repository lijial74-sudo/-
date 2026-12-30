"""GitHub 仓库自动同步、三路合并、模型冲突融合、门禁测试与拓展集成测试。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import os
import sys
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite import update_recovery as recovery
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer
from dafeiyu_lite.integrations.plugins import PluginError
from dafeiyu_lite.self_updater import (
    DEFAULT_BRANCH,
    DEFAULT_REPO_SLUG,
    DEFAULT_REPO_URL,
    SelfUpdateError,
    SelfUpdater,
    UpdateSettings,
    is_protected_rel_path,
    merge_changelog_json_texts,
    merge_version_texts,
    normalize_branch,
    normalize_repo_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_lf(path: Path, text: str) -> None:
    """统一写 LF 换行，确保 Windows 测试夹具与隔离暂存仓 Git 配置一致。"""
    path.write_text(text, encoding="utf-8", newline="\n")


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sample_upstream_and_live(base_tmp: Path) -> tuple[Path, Path, Path]:
    """创建本地裸上游仓库、作者工作克隆与无 .git 的模拟线上部署目录。"""
    bare_repo = base_tmp / "upstream.git"
    author_repo = base_tmp / "author_work"
    live_dir = base_tmp / "live_app"
    bare_repo.mkdir()
    author_repo.mkdir()
    live_dir.mkdir()

    _git(["init", "--bare", "-b", "main"], bare_repo)
    _git(["init", "-b", "main"], author_repo)
    _git(["config", "user.name", "Upstream Author"], author_repo)
    _git(["config", "user.email", "author@example.com"], author_repo)
    _git(["remote", "add", "origin", str(bare_repo)], author_repo)

    # v1.0.0 初始代码
    _write_lf(author_repo / "VERSION", "1.0.0\n")
    (author_repo / "dafeiyu_lite").mkdir()
    _write_lf(author_repo / "dafeiyu_lite" / "__init__.py", '__version__ = "1.0.0"\n')
    _write_lf(author_repo / "dafeiyu_lite" / "web_auth.py", "AUTH_REV = 'live_custom_auth'\n")
    _write_lf(
        author_repo / "dafeiyu_lite" / "feature_mod.py",
        "def greet():\n    return 'hello v1'\n",
    )
    (author_repo / "tests").mkdir()
    smoke_src = (
        "import unittest\n"
        "from dafeiyu_lite import feature_mod\n"
        "class SmokeTest(unittest.TestCase):\n"
        "    def test_greet(self):\n"
        "        self.assertTrue(feature_mod.greet())\n"
    )
    _write_lf(author_repo / "tests" / "test_smoke.py", smoke_src)
    _git(["add", "-A"], author_repo)
    _git(["commit", "-m", "chore: initial v1.0.0"], author_repo)
    _git(["push", "-u", "origin", "main"], author_repo)

    # 模拟线上目录（无 .git + 独有运行期/私密资产）
    _write_lf(live_dir / "VERSION", "1.0.0\n")
    (live_dir / "dafeiyu_lite").mkdir()
    _write_lf(live_dir / "dafeiyu_lite" / "__init__.py", '__version__ = "1.0.0"\n')
    _write_lf(live_dir / "dafeiyu_lite" / "web_auth.py", "AUTH_REV = 'live_custom_auth'\n")
    _write_lf(
        live_dir / "dafeiyu_lite" / "feature_mod.py",
        "def greet():\n    return 'hello v1'\n",
    )
    (live_dir / "tests").mkdir()
    _write_lf(live_dir / "tests" / "test_smoke.py", smoke_src)
    (live_dir / "runtime").mkdir()
    (live_dir / "runtime" / "dafeiyu_lite.sqlite3").write_text("SECRET_DB_CONTENT", encoding="utf-8")
    (live_dir / "data" / "stickers").mkdir(parents=True)
    (live_dir / "data" / "stickers" / "fish.gif").write_bytes(b"GIF89a-protected")
    (live_dir / "data" / "persona_v2.md").write_text("LIVE_CUSTOM_PERSONA", encoding="utf-8")
    (live_dir / ".env").write_text("QQ_APP_SECRET=do_not_touch\n", encoding="utf-8")
    return bare_repo, author_repo, live_dir


class SelfUpdaterUnitTests(unittest.TestCase):
    def test_normalize_repo_and_branch_and_protection(self) -> None:
        self.assertEqual(DEFAULT_REPO_URL, "https://github.com/lijial74-sudo/-.git")
        self.assertEqual(DEFAULT_REPO_SLUG, "lijial74-sudo/-")
        self.assertEqual(DEFAULT_BRANCH, "main")
        default_settings = UpdateSettings()
        self.assertEqual(default_settings.repo_url, "https://github.com/lijial74-sudo/-.git")
        self.assertEqual(default_settings.public_config()["repo_url"], "https://github.com/lijial74-sudo/-.git")
        self.assertEqual(UpdateSettings.from_config({}).repo_url, "https://github.com/lijial74-sudo/-.git")

        url_def, slug_def = normalize_repo_url("")
        self.assertEqual(url_def, "https://github.com/lijial74-sudo/-.git")
        self.assertEqual(slug_def, "lijial74-sudo/-")

        url_primary, slug_primary = normalize_repo_url("lijial74-sudo/-")
        self.assertEqual(url_primary, "https://github.com/lijial74-sudo/-.git")
        self.assertEqual(slug_primary, "lijial74-sudo/-")

        url, slug = normalize_repo_url("Zuo-yan/dafeiyu-lite")
        self.assertEqual(url, "https://github.com/Zuo-yan/dafeiyu-lite.git")
        self.assertEqual(slug, "Zuo-yan/dafeiyu-lite")

        url2, slug2 = normalize_repo_url("https://github.com/octocat/hello-world")
        self.assertEqual(url2, "https://github.com/octocat/hello-world.git")
        self.assertEqual(slug2, "octocat/hello-world")

        with self.assertRaises(SelfUpdateError):
            normalize_repo_url("http://127.0.0.1/repo.git")
        with self.assertRaises(SelfUpdateError):
            normalize_repo_url("https://user:pass@github.com/a/b.git")
        with self.assertRaises(SelfUpdateError):
            normalize_repo_url("https://192.168.1.10/a/b.git")

        self.assertEqual(normalize_branch("main"), "main")
        with self.assertRaises(SelfUpdateError):
            normalize_branch("../bad")

        self.assertTrue(is_protected_rel_path("runtime/dafeiyu_lite.sqlite3"))
        self.assertTrue(is_protected_rel_path("data/stickers/abc.gif"))
        self.assertTrue(is_protected_rel_path("data/persona_v2.md"))
        self.assertTrue(is_protected_rel_path(".env"))
        self.assertTrue(is_protected_rel_path("dafeiyu_lite/web_auth.py", allow_web_auth_update=False))
        self.assertFalse(is_protected_rel_path("dafeiyu_lite/web_auth.py", allow_web_auth_update=True))
        self.assertFalse(is_protected_rel_path("dafeiyu_lite/bot.py"))

    def test_deterministic_changelog_and_version_merge(self) -> None:
        ours = json.dumps({
            "releases": [
                {"version": "0.32.1", "date": "2026-12-26", "title": "local fix", "highlights": ["本地修正"]},
                {"version": "0.31.0", "date": "2026-12-25", "title": "old", "highlights": ["历史"]},
            ]
        })
        theirs = json.dumps({
            "releases": [
                {"version": "0.33.0", "date": "2026-12-27", "title": "upstream feat", "highlights": ["上游新功能"]},
                {"version": "0.31.0", "date": "2026-12-25", "title": "old", "highlights": ["历史"]},
            ]
        })
        merged = json.loads(merge_changelog_json_texts(ours, theirs))
        vers = [r["version"] for r in merged["releases"]]
        self.assertEqual(vers, ["0.33.0", "0.32.1", "0.31.0"])
        self.assertEqual(merge_version_texts("0.32.1\n", "0.33.0\n").strip(), "0.33.0")

    def test_clean_update_deploy_protects_assets_and_supports_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfy-upd-clean-") as td:
            base = Path(td)
            bare_repo, author_repo, live_dir = _init_sample_upstream_and_live(base)

            # 上游新增功能，鉴权模块与线上版本一致。
            _write_lf(author_repo / "VERSION", "1.1.0\n")
            _write_lf(author_repo / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(
                author_repo / "dafeiyu_lite" / "new_upstream_feature.py",
                "def magic():\n    return 42\n",
            )
            _git(["add", "-A"], author_repo)
            _git(["commit", "-m", "feat: add new_upstream_feature (v1.1.0)"], author_repo)
            _git(["push", "origin", "main"], author_repo)

            updater = SelfUpdater(
                app_root=live_dir,
                runtime_dir=live_dir / "runtime",
                allow_local_repos=True,
            )
            settings = UpdateSettings(
                repo_url=str(bare_repo),
                branch="main",
                auto_restart=False,
                run_unit_tests=True,
                allow_web_auth_update=False,
            )

            chk = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk["ok"])
            self.assertTrue(chk["has_update"])
            self.assertEqual(chk["behind_count"], 1)
            self.assertEqual(chk["remote_version"], "1.1.0")

            # 先走半自动预合并确认（apply_deploy=False）
            staged = asyncio.run(updater.run_update(settings, apply_deploy=False, trigger="test"))
            self.assertTrue(staged["ok"], staged)
            self.assertTrue(staged["ready_to_deploy"])
            self.assertFalse(staged["deployed"])
            self.assertEqual((live_dir / "VERSION").read_text(encoding="utf-8").strip(), "1.0.0")

            # 再确认正式部署（apply_deploy=True）
            res = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="test"))
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["deployed"])
            self.assertEqual(res["to_version"], "1.1.0")
            self.assertEqual((live_dir / "VERSION").read_text(encoding="utf-8").strip(), "1.1.0")
            self.assertTrue((live_dir / "dafeiyu_lite" / "new_upstream_feature.py").is_file())

            # 受保护文件绝对未被覆盖
            self.assertEqual((live_dir / "dafeiyu_lite" / "web_auth.py").read_text(encoding="utf-8").strip(), "AUTH_REV = 'live_custom_auth'")
            self.assertEqual((live_dir / "data" / "persona_v2.md").read_text(encoding="utf-8"), "LIVE_CUSTOM_PERSONA")
            self.assertEqual((live_dir / "data" / "stickers" / "fish.gif").read_bytes(), b"GIF89a-protected")
            self.assertEqual((live_dir / "runtime" / "dafeiyu_lite.sqlite3").read_text(encoding="utf-8"), "SECRET_DB_CONTENT")

            # 一键回滚至 v1.0.0
            rb = asyncio.run(updater.rollback(settings))
            self.assertTrue(rb["ok"], rb)
            self.assertEqual((live_dir / "VERSION").read_text(encoding="utf-8").strip(), "1.0.0")
            self.assertEqual((live_dir / "data" / "persona_v2.md").read_text(encoding="utf-8"), "LIVE_CUSTOM_PERSONA")

    def test_conflict_resolution_and_auto_repair_with_llm(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfy-upd-conflict-") as td:
            base = Path(td)
            bare_repo, author_repo, live_dir = _init_sample_upstream_and_live(base)

            # 线上本地做了独有定制
            _write_lf(
                live_dir / "dafeiyu_lite" / "feature_mod.py",
                "def greet():\n    return 'hello local custom'\n\ndef local_only():\n    return 'kept'\n",
            )

            # 上游修改同一文件的同一区域并新增测试断言
            _write_lf(author_repo / "VERSION", "1.2.0\n")
            _write_lf(author_repo / "dafeiyu_lite" / "__init__.py", '__version__ = "1.2.0"\n')
            _write_lf(
                author_repo / "dafeiyu_lite" / "feature_mod.py",
                "def greet():\n    return 'hello upstream v2'\n\ndef upstream_only():\n    return 'new_feat'\n",
            )
            _write_lf(
                author_repo / "tests" / "test_smoke.py",
                "import unittest\n"
                "from dafeiyu_lite import feature_mod\n"
                "class SmokeTest(unittest.TestCase):\n"
                "    def test_both(self):\n"
                "        self.assertEqual(feature_mod.upstream_only(), 'new_feat')\n",
            )
            _git(["add", "-A"], author_repo)
            _git(["commit", "-m", "feat: upgrade feature_mod (v1.2.0)"], author_repo)
            _git(["push", "origin", "main"], author_repo)

            calls: list[str] = []

            async def fake_llm(prompt: str, purpose: str) -> tuple[str, str]:
                calls.append(purpose)
                if purpose == "merge_conflict":
                    # 模拟第一次合并漏写 upstream_only 返回值，触发门禁测试失败后再自动自修
                    return (
                        "```python\n"
                        "def greet():\n    return 'hello merged'\n\n"
                        "def local_only():\n    return 'kept'\n\n"
                        "def upstream_only():\n    return 'wrong_first_try'\n"
                        "```\n",
                        "gemini-4-neon-high",
                    )
                if purpose == "repair_verify":
                    return (
                        "```python\n"
                        "def greet():\n    return 'hello merged'\n\n"
                        "def local_only():\n    return 'kept'\n\n"
                        "def upstream_only():\n    return 'new_feat'\n"
                        "```\n",
                        "gemini-4-neon-high",
                    )
                return "融合了本地定制与上游新功能并通过门禁自修。", "gemini-helium-low"

            updater = SelfUpdater(
                app_root=live_dir,
                runtime_dir=live_dir / "runtime",
                llm_complete=fake_llm,
                allow_local_repos=True,
            )
            settings = UpdateSettings(
                repo_url=str(bare_repo),
                branch="main",
                auto_restart=False,
                run_unit_tests=True,
            )
            res = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="test_conflict"))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["merge_mode"], "ai_conflict_merge")
            self.assertIn("dafeiyu_lite/feature_mod.py", res["ai_resolved_files"])
            self.assertIn("merge_conflict", calls)
            self.assertIn("repair_verify", calls)
            merged_live = (live_dir / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8")
            self.assertIn("local_only", merged_live)
            self.assertIn("new_feat", merged_live)

    def test_checked_commit_same_version_and_rollback_state(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live/"runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False)
            for name in ("first", "second"):
                (author / "dafeiyu_lite" / (name + ".py")).write_text("a = 1\n")
                _git(["add", "-A"], author)
                _git(["commit", "-m", name], author)
                _git(["push", "origin", "main"], author)
                if name == "first":
                    checked = asyncio.run(updater.check_updates(settings))
                    self.assertTrue(checked["has_update"], checked)
                    sha = updater.get_snapshot()["last_remote_sha"]
            stale = asyncio.run(updater.run_update(settings, expected_sha=sha))
            self.assertFalse(stale["ok"])
            self.assertFalse((live/"dafeiyu_lite/first.py").exists())
            self.assertTrue(asyncio.run(updater.run_update(settings))["ok"])
            self.assertTrue((live/"dafeiyu_lite/second.py").exists())
            self.assertTrue(asyncio.run(updater.rollback(settings))["ok"])
            self.assertFalse((live/"dafeiyu_lite/second.py").exists())
            self.assertTrue(asyncio.run(updater.check_updates(settings))["has_update"])
            status = updater.get_snapshot()
            self.assertEqual(status["skipped_sha"], status["last_remote_sha"])

    def test_partial_write_failure_and_scheduled_conflict_preserve_live(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            llm = AsyncMock()
            updater = SelfUpdater(app_root=live, runtime_dir=live/"runtime", allow_local_repos=True,
                                  llm_complete=llm)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False)
            _write_lf(author/"VERSION", "1.1.0\n")
            _write_lf(author/"dafeiyu_lite/__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(author/"dafeiyu_lite/feature_mod.py", "def greet(): return 42\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "release"], author)
            _git(["push", "origin", "main"], author)
            original = (live/"dafeiyu_lite/feature_mod.py").read_text()
            writes = []

            def fail_second_write(src, dst):
                if writes:
                    raise OSError("disk full")
                recovery._sync_file_atomic(src, dst)
                writes.append(dst)

            with patch("dafeiyu_lite.self_updater._sync_file_atomic", side_effect=fail_second_write):
                failed = asyncio.run(updater.run_update(settings, trigger="webui"))
            self.assertFalse(failed["ok"])
            self.assertIn("disk full", failed["error"])
            self.assertEqual(writes, [live / "VERSION"])
            self.assertEqual((live/"VERSION").read_text(), "1.0.0\n")
            self.assertEqual((live/"dafeiyu_lite/feature_mod.py").read_text(), original)
            _write_lf(live/"dafeiyu_lite/feature_mod.py", "def greet(): return 12\n")
            failed = asyncio.run(updater.run_update(settings, apply_deploy=False, trigger="auto_schedule"))
            self.assertFalse(failed["ok"])
            self.assertIn("冲突", failed["error"])
            self.assertIn("dafeiyu_lite/feature_mod.py", failed["error"])
            snap_err = updater.get_snapshot(settings)
            tb = snap_err["last_troubleshoot"]
            self.assertEqual(tb.get("code"), "conflict")
            self.assertIn("dafeiyu_lite/feature_mod.py", tb.get("files", []))
            self.assertTrue(tb.get("steps"))
            self.assertTrue(tb.get("can_reset_staging"))
            self.assertIn("12", (live/"dafeiyu_lite/feature_mod.py").read_text())
            llm.assert_not_awaited()
            # 重置暂存缓存并重检：不碰运行目录自定义内容，且清除旧错误诊断
            reset_res = asyncio.run(updater.reset_staging_and_check(settings))
            self.assertTrue(reset_res["ok"], reset_res)
            self.assertEqual(updater.get_snapshot(settings)["last_troubleshoot"], {})
            self.assertIn("12", (live/"dafeiyu_lite/feature_mod.py").read_text())

    def test_external_upgrade_reanchors_staging_baseline_without_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False, run_unit_tests=True)

            chk0 = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk0["ok"])
            self.assertFalse(chk0["has_update"])

            _write_lf(author / "VERSION", "1.1.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'hello v1.1'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: v1.1.0"], author)
            _git(["push", "origin", "main"], author)

            _write_lf(author / "VERSION", "1.2.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.2.0"\n')
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'hello v1.2'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: v1.2.0"], author)
            _git(["push", "origin", "main"], author)

            # 模拟外部手动把运行目录升级到 v1.1.0（未经过 self_updater）
            _write_lf(live / "VERSION", "1.1.0\n")
            _write_lf(live / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(live / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'hello v1.1'\n")

            chk1 = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk1["ok"], chk1)
            self.assertEqual(chk1["local_version"], "1.1.0")
            self.assertEqual(chk1["remote_version"], "1.2.0")
            self.assertEqual(chk1["behind_count"], 1)

            res = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="webui"))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["merge_mode"], "clean_merge")
            self.assertEqual(res["to_version"], "1.2.0")
            self.assertIn("hello v1.2", (live / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"))

    def test_crlf_live_files_do_not_cause_false_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            # 模拟 Windows 打包上传产生的 CRLF 运行目录文件（内容与上游完全一致，仅换行符不同）
            (live / "VERSION").write_bytes(b"1.0.0\r\n")
            (live / "dafeiyu_lite" / "feature_mod.py").write_bytes(b"def greet():\r\n    return 'hello v1'\r\n")

            _write_lf(author / "VERSION", "1.1.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'hello v1.1 lf'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: v1.1.0 lf"], author)
            _git(["push", "origin", "main"], author)

            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False, run_unit_tests=True)
            chk = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk["ok"], chk)
            self.assertEqual(chk["behind_count"], 1)

            res = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="webui"))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["merge_mode"], "clean_merge")
            self.assertEqual(res["to_version"], "1.1.0")
            self.assertEqual((live / "VERSION").read_bytes(), b"1.1.0\n")
            self.assertNotIn(b"\r\n", (live / "dafeiyu_lite" / "feature_mod.py").read_bytes())

    def test_same_version_followup_commit_reanchors_precisely(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False, run_unit_tests=True)

            # 同版本 v1.1.0 先发提交 A（改 VERSION），再追加提交 B（不改 VERSION，改 feature_mod），随后发 v1.2.0
            _write_lf(author / "VERSION", "1.1.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'v1.1 commit A'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: v1.1.0 commit A"], author)

            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'v1.1 commit B'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "perf: v1.1.0 followup commit B"], author)

            _write_lf(author / "VERSION", "1.2.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.2.0"\n')
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'v1.2 commit C'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: v1.2.0 commit C"], author)
            _git(["push", "origin", "main"], author)

            # 模拟外部已部署到同版本追加提交 B（v1.1.0），应精确锚定到 B 而非 A，且干净升到 v1.2.0
            _write_lf(live / "VERSION", "1.1.0\n")
            _write_lf(live / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(live / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'v1.1 commit B'\n")

            chk = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk["ok"], chk)
            self.assertEqual(chk["behind_count"], 1)

            res = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="webui"))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["merge_mode"], "clean_merge")
            self.assertEqual(res["to_version"], "1.2.0")
            self.assertIn("v1.2 commit C", (live / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"))

    def test_confirmed_upstream_align_resolves_conflict_safely_and_protects_assets(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            _write_lf(live / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'local conflicting edit'\n")

            _write_lf(author / "VERSION", "1.1.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'upstream authoritative'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: upstream v1.1.0"], author)
            _git(["push", "origin", "main"], author)

            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False, run_unit_tests=True)

            # 默认 webui 同步必先拦截并给出可对齐指引，绝不静默覆盖
            blocked = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="webui"))
            self.assertFalse(blocked["ok"])
            snap = updater.get_snapshot(settings)
            self.assertTrue(snap["last_troubleshoot"].get("can_align_upstream"))
            self.assertIn("local conflicting edit", (live / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"))

            # 经用户二次确认后以远端为准对齐冲突：打备份、过门禁、且不碰受保护资产
            aligned = asyncio.run(
                updater.run_update(settings, apply_deploy=True, trigger="webui", prefer_upstream_on_conflict=True)
            )
            self.assertTrue(aligned["ok"], aligned)
            self.assertEqual(aligned["merge_mode"], "upstream_align_merge")
            self.assertEqual(aligned["to_version"], "1.1.0")
            self.assertIn("upstream authoritative", (live / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"))
            self.assertEqual((live / "data" / "persona_v2.md").read_text(encoding="utf-8"), "LIVE_CUSTOM_PERSONA")
            self.assertEqual((live / "dafeiyu_lite" / "web_auth.py").read_text(encoding="utf-8").strip(), "AUTH_REV = 'live_custom_auth'")
            self.assertEqual((live / "runtime" / "dafeiyu_lite.sqlite3").read_text(encoding="utf-8"), "SECRET_DB_CONTENT")
            self.assertTrue(updater.list_backups())

    def test_bidirectional_local_and_upstream_merge_and_push_to_github(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            # 1) 本地做了尚未推到 GitHub 的新增模块改动
            _write_lf(live / "dafeiyu_lite" / "local_helper.py", "def helper():\n    return 'from_local'\n")
            # 2) 同时 GitHub 远端也推了新功能并递增版本
            _write_lf(author / "VERSION", "1.1.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(author / "dafeiyu_lite" / "upstream_helper.py", "def upstream():\n    return 'from_github'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: upstream_helper (v1.1.0)"], author)
            _git(["push", "origin", "main"], author)

            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False, run_unit_tests=True)

            chk = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk["ok"], chk)
            self.assertEqual(chk["behind_count"], 1)
            self.assertGreaterEqual(chk["ahead_count"], 1)
            self.assertIn("dafeiyu_lite/local_helper.py", chk["local_changed_files"])

            # 合并本地与 GitHub 更新，部署到本地并把合并结果推回远端仓库
            res = asyncio.run(
                updater.run_update(settings, apply_deploy=True, trigger="webui", push_to_github=True)
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["deployed"])
            self.assertTrue(res["pushed"])
            self.assertIn("dafeiyu_lite/local_helper.py", res["pushed_files"])
            self.assertTrue((live / "dafeiyu_lite" / "upstream_helper.py").is_file())
            self.assertTrue((live / "dafeiyu_lite" / "local_helper.py").is_file())

            # 拉取远端仓库验证：远端同时包含本地与上游双方代码，且不含任何私密受保护文件
            _git(["pull", "origin", "main"], author)
            self.assertTrue((author / "dafeiyu_lite" / "local_helper.py").is_file())
            self.assertTrue((author / "dafeiyu_lite" / "upstream_helper.py").is_file())
            self.assertFalse((author / ".env").exists())
            self.assertFalse((author / "data" / "persona_v2.md").exists())

            # 推回后再次检查应完全同步（ahead=0, behind=0）
            chk_after = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk_after["ok"])
            self.assertEqual(chk_after["behind_count"], 0)
            self.assertEqual(chk_after["ahead_count"], 0)

    def test_remote_lower_version_overrides_commit_counts(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            cfg = UpdateSettings(repo_url=str(bare), auto_restart=False)
            asyncio.run(updater.check_updates(cfg))
            _write_lf(live / "VERSION", "0.55.2\n")
            _write_lf(author / "VERSION", "0.53.4\n")
            _git(["commit", "-am", "older release with new commit"], author)
            _git(["push", "origin", "main"], author)
            result = asyncio.run(updater.check_updates(cfg))
            self.assertTrue(result["ok"], result)
            self.assertGreater(result["behind_count"], 0)
            self.assertGreater(result["ahead_count"], 0)
            self.assertFalse(result["has_update"])
            self.assertIn("无法反向更新", result["version_block"])
            self.assertEqual(updater.get_snapshot(cfg)["status"], "version_blocked")
            for deploy, push in [(False, False), (True, False), (True, True)]:
                res = asyncio.run(updater.run_update(cfg, apply_deploy=deploy, push_to_github=push))
                self.assertFalse(res["ok"])
                self.assertIn("低于", res["error"])
            self.assertEqual((live / "VERSION").read_text().strip(), "0.55.2")
            _write_lf(author / "VERSION", "0.55.3\n")
            _git(["commit", "-am", "new release"], author)
            _git(["push", "origin", "main"], author)
            fresh = asyncio.run(updater.check_updates(cfg))
            self.assertTrue(fresh["has_update"])
            self.assertFalse(fresh["version_block"])

    def test_local_only_update_and_secret_push_guard(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False, run_unit_tests=True)

            # 情况 A：本地误写了疑似 GitHub PAT，推送门禁必须拦截
            _write_lf(live / "dafeiyu_lite" / "oops_secret.py", "TOKEN = 'ghp_1234567890abcdefghij1234567890'\n")
            blocked = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="webui", push_to_github=True))
            self.assertFalse(blocked["ok"])
            self.assertIn("敏感凭据", blocked["error"])

            # 情况 B：移除敏感内容并提交干净本地版本更新（高于远端版本），仅推回 GitHub 无需无意义重启
            (live / "dafeiyu_lite" / "oops_secret.py").unlink()
            _write_lf(live / "VERSION", "1.0.1\n")
            _write_lf(live / "dafeiyu_lite" / "__init__.py", '__version__ = "1.0.1"\n')
            _write_lf(live / "dafeiyu_lite" / "clean_local.py", "VALUE = 'ok'\n")
            pushed = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="webui", push_to_github=True))
            self.assertTrue(pushed["ok"], pushed)
            self.assertTrue(pushed["pushed"])
            self.assertEqual(pushed["merge_mode"], "local_push_only")
            _git(["pull", "origin", "main"], author)
            self.assertEqual((author / "VERSION").read_text(encoding="utf-8").strip(), "1.0.1")
            self.assertTrue((author / "dafeiyu_lite" / "clean_local.py").is_file())

    def test_webui_confirmed_ai_merge_and_push_to_github(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            _write_lf(live / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'local_v'\n")

            _write_lf(author / "VERSION", "1.1.0\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "1.1.0"\n')
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'remote_v'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "feat: remote_v (v1.1.0)"], author)
            _git(["push", "origin", "main"], author)

            async def fake_llm(prompt: str, purpose: str) -> tuple[str, str]:
                if purpose == "merge_conflict":
                    return "```python\ndef greet():\n    return 'local_and_remote_fused'\n```\n", "gemini-4-neon"
                return "AI 已融合本地与远端改动。", "gemini-helium"

            updater = SelfUpdater(
                app_root=live, runtime_dir=live / "runtime", allow_local_repos=True, llm_complete=fake_llm,
            )
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False, run_unit_tests=True)

            res = asyncio.run(
                updater.run_update(
                    settings,
                    apply_deploy=True,
                    trigger="webui",
                    conflict_strategy="ai_merge",
                    push_to_github=True,
                )
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["merge_mode"], "ai_conflict_merge")
            self.assertTrue(res["deployed"])
            self.assertTrue(res["pushed"])
            self.assertIn("local_and_remote_fused", (live / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"))
            _git(["pull", "origin", "main"], author)
            self.assertIn("local_and_remote_fused", (author / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"))

    def test_integrity_errors_cannot_be_reported_as_passed(self):
        with tempfile.TemporaryDirectory() as td:
            _, author, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live/"runtime")
            updater.repo_dir = author
            original = (live/"dafeiyu_lite/web_auth.py").read_bytes()
            (author/"dafeiyu_lite/web_auth.py").write_text("AUTH_REV = 'changed'\n")
            report = asyncio.run(updater._verify_staging(run_unit_tests=False))
            self.assertFalse(report["ok"])
            self.assertIn("鉴权", report["error_summary"])
            self.assertEqual((live/"dafeiyu_lite/web_auth.py").read_bytes(), original)
            (author/"dafeiyu_lite/web_auth.py").write_bytes(original)
            (author/"tests/test_smoke.py").unlink()
            (author/"dafeiyu_lite/__init__.py").unlink()
            report = asyncio.run(updater._verify_staging(run_unit_tests=True))
            self.assertFalse(report["ok"])
            self.assertIn("缺少测试", report["error_summary"])
            self.assertIn("__init__.py", report["error_summary"])

    def test_edits_during_verification_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            bare, author, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live/"runtime", allow_local_repos=True)
            (author/"dafeiyu_lite/new.py").write_text("added = True\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "new module"], author)
            _git(["push", "origin", "main"], author)
            settings = UpdateSettings(repo_url=str(bare), auto_restart=False)

            async def change_during_tests(**kwargs):
                (live/"dafeiyu_lite/local.py").write_text("custom = 1\n")
                return {"ok": True}

            with patch.object(updater, "_verify_staging", side_effect=change_during_tests):
                result = asyncio.run(updater.run_update(settings))
            self.assertFalse(result["ok"])
            self.assertIn("本地代码发生变化", result["error"])
            self.assertFalse((live/"dafeiyu_lite/new.py").exists())
            self.assertEqual((live/"dafeiyu_lite/local.py").read_text(), "custom = 1\n")
            with patch.object(updater, "_auto_deploy_blocker", return_value=""), \
                    patch.object(updater, "chat_busy", return_value=True):
                result = asyncio.run(updater.run_update(settings, trigger="auto_schedule"))
            self.assertTrue(result["ready_to_deploy"])
            self.assertFalse((live/"dafeiyu_lite/new.py").exists())

    def test_watchdog_recovers_code_and_quarantines_failed_revision(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, live = _init_sample_upstream_and_live(Path(td))
            updater = SelfUpdater(app_root=live, runtime_dir=live/"runtime")
            backup = updater._create_live_backup()
            folder = updater.updater_dir
            new = live/"dafeiyu_lite/new.py"
            new.write_text("extra = 1\n")
            (live/"VERSION").write_text("1.1.0\n")
            recovery.write_json(updater.manifest_path, {"dafeiyu_lite/new.py": recovery.file_hash(new)})
            recovery.write_json(folder/"active.json", {"port": 18080, "expected": "1.1.0", "boot": "old",
                                                       "backup": backup.name})
            updater._state.update(last_applied_sha="bad_revision", last_remote_sha="bad_revision")
            updater._save_state()
            with patch.object(recovery, "poll_health", return_value=False):
                self.assertEqual(recovery.run_watchdog(live), 0)
            self.assertFalse(new.exists())
            self.assertEqual((live/"VERSION").read_text().strip(), "1.0.0")
            self.assertEqual((live/"data/persona_v2.md").read_text(), "LIVE_CUSTOM_PERSONA")
            (folder/"restart.request").replace(folder/"active.json")
            with patch.object(recovery, "poll_health", return_value=True) as health:
                self.assertEqual(recovery.run_watchdog(live), 0)
                health.assert_called_once_with(18080, "1.0.0", "old")
            status = updater.get_snapshot()
            self.assertEqual(status["status"], "rolled_back")
            self.assertEqual(status["skipped_sha"], "bad_revision")
            self.assertEqual(status["history"][0]["action"], "rollback")

    def test_environment_and_managed_file_boundary(self):
        for path in ("data/persona_v2.md", "runtime/x", "outside.py", "extensions/.env", "data/stickers/x.jpg"):
            self.assertTrue(is_protected_rel_path(path))
        self.assertFalse(is_protected_rel_path("data/stickers_manifest.json"))
        for url in ("https://github.com/o/x?auth=secret", "https://other.invalid/a/b", "a/..",
                    "https://github.com/owner/repo/tree/main", "https://github.com/owner/repo#main"):
            with self.assertRaises(SelfUpdateError):
                normalize_repo_url(url)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            updater = SelfUpdater(app_root=root, runtime_dir=root/"runtime")
            with patch.dict(os.environ, {"QQ_APP_SECRET":"example-only"}):
                code = "import os;print('QQ_APP_SECRET' in os.environ)"
                _, out, _ = asyncio.run(updater._run_cmd([sys.executable, "-c", code]))
                self.assertEqual(out.strip(), "False")
            (root/"dafeiyu_lite").mkdir()
            (root/"dafeiyu_lite/link").symlink_to(root)
            with self.assertRaises(SelfUpdateError):
                updater._create_live_backup()

    def test_same_version_local_priority_sync_linear_verified_and_protects_secrets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfy-upd-samever-local-") as td:
            base = Path(td)
            bare, author, live = _init_sample_upstream_and_live(base)

            # 将本地和远端统一设置为同一版本 v0.55.3，且远端包含非受管文件 .gitignore
            _write_lf(author / "VERSION", "0.55.3\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "0.55.3"\n')
            _write_lf(author / ".gitignore", "__pycache__/\n.env\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "chore: align v0.55.3"], author)
            _git(["push", "origin", "main"], author)
            remote_head_before = _git(["rev-parse", "HEAD"], author)

            _write_lf(live / "VERSION", "0.55.3\n")
            _write_lf(live / "dafeiyu_lite" / "__init__.py", '__version__ = "0.55.3"\n')
            # 本地在同一版本下修改了受管代码并新增受管模块，同时存在未跟踪私密文件
            _write_lf(
                live / "dafeiyu_lite" / "feature_mod.py",
                "def greet():\n    return 'hello local priority v0.55.3'\n",
            )
            _write_lf(live / "dafeiyu_lite" / "local_only_mod.py", "FLAG = 'local_priority'\n")
            _write_lf(live / "private_untracked_notes.txt", "DO_NOT_PUSH_PRIVATE_NOTES\n")

            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), branch="main", auto_restart=False, run_unit_tests=True)

            chk = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk["ok"], chk)
            self.assertEqual(chk["version_relation"], "same")
            self.assertTrue(chk["same_version_code_diff"])
            self.assertTrue(chk["local_priority_sync_available"])
            self.assertIn("同版本号本地代码优先级更高", chk["same_version_summary"])
            self.assertIn("dafeiyu_lite/feature_mod.py", chk["remote_diff_files"])
            self.assertIn("dafeiyu_lite/local_only_mod.py", chk["remote_diff_files"])

            snap = updater.get_snapshot(settings)
            self.assertTrue(snap["same_version_code_diff"])
            self.assertTrue(snap["local_priority_sync_available"])
            self.assertEqual(snap["primary_repo_url"], "https://github.com/lijial74-sudo/-.git")

            # 校验门禁失败时必须拦截推送，远端保持不变
            _write_lf(live / "dafeiyu_lite" / "broken_tmp.py", "def broken(:\n")
            bad = asyncio.run(
                updater.run_update(settings, apply_deploy=True, trigger="webui", sync_remote_to_local=True)
            )
            self.assertFalse(bad["ok"])
            self.assertIn("门禁校验未通过", bad["error"])
            self.assertEqual(_git(["rev-parse", "refs/heads/main"], bare), remote_head_before)
            (live / "dafeiyu_lite" / "broken_tmp.py").unlink()

            # 定时任务不允许自动覆盖远端
            sched = asyncio.run(
                updater.run_update(settings, apply_deploy=True, trigger="auto_schedule", sync_remote_to_local=True)
            )
            self.assertFalse(sched["ok"])
            self.assertIn("定时任务", sched["error"])

            # 正常显式本地优先同步：跑完门禁、在远端 HEAD 之上线性提交（不 force-push）
            res = asyncio.run(
                updater.run_update(
                    settings,
                    apply_deploy=True,
                    trigger="webui",
                    expected_sha=remote_head_before,
                    sync_remote_to_local=True,
                )
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["pushed"])
            self.assertFalse(res["deployed"])
            self.assertEqual(res["merge_mode"], "local_priority_sync")
            self.assertTrue(res["verify"]["ok"])
            self.assertIn("dafeiyu_lite/feature_mod.py", res["pushed_files"])
            self.assertIn("dafeiyu_lite/local_only_mod.py", res["pushed_files"])

            # 验证远端历史线性演进（旧 HEAD 必须是新 HEAD 的直接祖先）
            _git(["pull", "origin", "main"], author)
            remote_head_after = _git(["rev-parse", "HEAD"], author)
            self.assertNotEqual(remote_head_after, remote_head_before)
            self.assertEqual(_git(["rev-parse", "HEAD^"], author), remote_head_before)
            self.assertIn(
                "hello local priority v0.55.3",
                (author / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"),
            )
            self.assertTrue((author / "dafeiyu_lite" / "local_only_mod.py").is_file())
            self.assertTrue((author / ".gitignore").is_file())
            # 受保护资产与未跟踪私密文件绝不泄露至远端
            self.assertFalse((author / ".env").exists())
            self.assertFalse((author / "runtime").exists())
            self.assertFalse((author / "data" / "persona_v2.md").exists())
            self.assertFalse((author / "data" / "stickers").exists())
            self.assertFalse((author / "private_untracked_notes.txt").exists())

            # 同步后重新检查应完全一致
            chk_after = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk_after["ok"], chk_after)
            self.assertFalse(chk_after["same_version_code_diff"])
            self.assertFalse(chk_after["local_priority_sync_available"])
            self.assertEqual(chk_after["remote_diff_count"], 0)

    def test_same_version_diverged_conflict_normal_merge_protects_and_local_priority_syncs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfy-upd-samever-div-") as td:
            base = Path(td)
            bare, author, live = _init_sample_upstream_and_live(base)

            # 基线同版本 v0.55.3
            _write_lf(author / "VERSION", "0.55.3\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "0.55.3"\n')
            _write_lf(author / ".gitignore", "__pycache__/\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "chore: base v0.55.3"], author)
            _git(["push", "origin", "main"], author)

            _write_lf(live / "VERSION", "0.55.3\n")
            _write_lf(live / "dafeiyu_lite" / "__init__.py", '__version__ = "0.55.3"\n')

            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), branch="main", auto_restart=False, run_unit_tests=True)
            self.assertTrue(asyncio.run(updater.check_updates(settings))["ok"])

            # 同版本下：远端与本地同时修改同一文件的同一行，且远端多了一个受管文件 remote_extra.py
            _write_lf(
                author / "dafeiyu_lite" / "feature_mod.py",
                "def greet():\n    return 'remote same-version conflicting edit'\n",
            )
            _write_lf(author / "dafeiyu_lite" / "remote_extra.py", "EXTRA = 'remote_only'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "fix: remote same-version patch"], author)
            _git(["push", "origin", "main"], author)
            remote_head_before = _git(["rev-parse", "HEAD"], author)

            _write_lf(
                live / "dafeiyu_lite" / "feature_mod.py",
                "def greet():\n    return 'local same-version authoritative edit'\n",
            )

            chk = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk["ok"], chk)
            self.assertEqual(chk["version_relation"], "same")
            self.assertGreater(chk["behind_count"], 0)
            self.assertGreater(chk["ahead_count"], 0)
            self.assertTrue(chk["same_version_code_diff"])
            self.assertTrue(chk["local_priority_sync_available"])

            # 1) 默认三路合并必须保护冲突并停止，给出 can_sync_remote_to_local 指引
            blocked = asyncio.run(updater.run_update(settings, apply_deploy=True, trigger="webui"))
            self.assertFalse(blocked["ok"])
            self.assertIn("冲突", blocked["error"])
            tb = updater.get_snapshot(settings)["last_troubleshoot"]
            self.assertEqual(tb.get("code"), "conflict")
            self.assertTrue(tb.get("can_sync_remote_to_local"))
            self.assertIn(
                "local same-version authoritative edit",
                (live / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"),
            )

            # 2) 显式选择同版本本地优先同步：以本地受管文件为准，在远端 HEAD 之上线性提交，不 force-push
            synced = asyncio.run(
                updater.run_update(
                    settings,
                    apply_deploy=True,
                    trigger="webui",
                    expected_sha=remote_head_before,
                    conflict_strategy="prefer_local",
                    push_to_github=True,
                )
            )
            self.assertTrue(synced["ok"], synced)
            self.assertTrue(synced["pushed"])
            self.assertFalse(synced["deployed"])
            self.assertEqual(synced["merge_mode"], "local_priority_sync")

            _git(["pull", "origin", "main"], author)
            self.assertEqual(_git(["rev-parse", "HEAD^"], author), remote_head_before)
            self.assertIn(
                "local same-version authoritative edit",
                (author / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"),
            )
            self.assertFalse((author / "dafeiyu_lite" / "remote_extra.py").exists())
            self.assertTrue((author / ".gitignore").is_file())
            self.assertEqual(
                (author / "dafeiyu_lite" / "web_auth.py").read_text(encoding="utf-8").strip(),
                "AUTH_REV = 'live_custom_auth'",
            )

            # 3) 若远端版本严格高于本地，禁止本地优先覆盖高版本远端
            _write_lf(author / "VERSION", "0.55.4\n")
            _write_lf(author / "dafeiyu_lite" / "__init__.py", '__version__ = "0.55.4"\n')
            _git(["add", "-A"], author)
            _git(["commit", "-m", "chore: bump v0.55.4"], author)
            _git(["push", "origin", "main"], author)
            higher_sha = _git(["rev-parse", "HEAD"], author)

            chk_higher = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk_higher["ok"], chk_higher)
            self.assertEqual(chk_higher["version_relation"], "remote_newer")
            self.assertFalse(chk_higher["same_version_code_diff"])
            self.assertFalse(chk_higher["local_priority_sync_available"])
            deny = asyncio.run(
                updater.run_update(
                    settings,
                    apply_deploy=True,
                    trigger="webui",
                    expected_sha=higher_sha,
                    sync_remote_to_local=True,
                )
            )
            self.assertFalse(deny["ok"])
            self.assertIn("高于当前本地版本", deny["error"])

    def test_same_version_remote_ahead_only_still_offers_local_priority_sync(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfy-upd-samever-behind-") as td:
            base = Path(td)
            bare, author, live = _init_sample_upstream_and_live(base)

            updater = SelfUpdater(app_root=live, runtime_dir=live / "runtime", allow_local_repos=True)
            settings = UpdateSettings(repo_url=str(bare), branch="main", auto_restart=False, run_unit_tests=True)
            self.assertTrue(asyncio.run(updater.check_updates(settings))["ok"])

            # 远端同版本 v1.0.0 推了新提交（本地未修改，仅 behind > 0）
            _write_lf(author / "dafeiyu_lite" / "feature_mod.py", "def greet():\n    return 'remote v1 patch'\n")
            _git(["add", "-A"], author)
            _git(["commit", "-m", "fix: remote same-version patch"], author)
            _git(["push", "origin", "main"], author)
            remote_head = _git(["rev-parse", "HEAD"], author)

            chk = asyncio.run(updater.check_updates(settings))
            self.assertTrue(chk["ok"], chk)
            self.assertEqual(chk["behind_count"], 1)
            self.assertEqual(chk["ahead_count"], 0)
            self.assertTrue(chk["same_version_code_diff"])
            self.assertTrue(chk["local_priority_sync_available"])
            self.assertIn("dafeiyu_lite/feature_mod.py", chk["remote_diff_files"])

            synced = asyncio.run(
                updater.run_update(
                    settings,
                    apply_deploy=True,
                    trigger="webui",
                    expected_sha=remote_head,
                    sync_remote_to_local=True,
                )
            )
            self.assertTrue(synced["ok"], synced)
            self.assertTrue(synced["pushed"])
            _git(["pull", "origin", "main"], author)
            self.assertEqual(_git(["rev-parse", "HEAD^"], author), remote_head)
            self.assertIn("hello v1", (author / "dafeiyu_lite" / "feature_mod.py").read_text(encoding="utf-8"))


class BuiltinUpdaterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = AppConfig(runtime_dir=self.root, db_path=self.root/"test.db",
                                settings_path=self.root/"settings.json", stickers_dir=self.root/"empty",
                                stickers_manifest_path=self.root/"empty.json", embedding_enabled=False,
                                decision_enabled=False, extensions_local_dir=REPO_ROOT/"extensions",
                                plugins_dir=self.root/"plugins", extensions_catalog_url="")

    def make_hub(self):
        hub = RuntimeHub(self.config, load_persisted=False)
        self.addAsyncCleanup(hub.close)
        return hub

    async def test_native_switch_and_legacy_catalog(self):
        legacy = self.config.plugins_dir / "repo_auto_updater"
        legacy.mkdir(parents=True)
        (legacy/"plugin.json").write_text('{"plugin_id":"repo_auto_updater"}')
        hub = self.make_hub()
        mgr = hub.integrations
        self.assertTrue(hub.get_self_updater_status()["enabled"])
        self.assertTrue(hub.get_self_updater_status()["builtin"])
        self.assertEqual(mgr.list_summary()["installed_count"], 0)
        with patch.object(mgr.plugin_store, "fetch_catalog", new=AsyncMock(return_value={
            "plugins":[{"plugin_id":"repo_auto_updater","version":"1.0.0"}],
        })):
            self.assertNotIn("repo_auto_updater", str(await mgr.fetch_catalog()))
        for op in (mgr.install_catalog_plugin, mgr.uninstall_plugin):
            with self.assertRaises(PluginError):
                await op("repo_auto_updater")
        hub.save_updater_settings({"enabled": False, "github_token": "private-test-key"})
        self.assertFalse(await hub._maybe_auto_check_repo_update(now_ts=10_000))
        self.assertNotIn("private-test-key", self.config.integrations_config_path.read_text())
        other = self.make_hub()
        self.assertFalse(other.get_self_updater_status()["enabled"])
        self.assertTrue(other.get_self_updater_status()["settings"]["token_configured"])
        self.assertNotIn("private-test-key", str(other.get_self_updater_status()))

    async def test_web_rejects_ambiguous_requests_and_migrates_config(self):
        self.config.integrations_config_path.write_text(json.dumps({
            "repo_auto_updater": {"enabled": False, "branch":"release", "check_interval_hours":"12",
                                  "auto_restart":"false", "allow_web_auth_update":"true"},
        }))
        hub = self.make_hub()
        route = "/api/self-updater/"
        self.assertFalse(hub._updater_settings().allow_web_auth_update)
        async with TestClient(TestServer(WebUIServer(hub).app)) as client:
            status = await (await client.get(route+"status")).json()
            self.assertFalse(status["enabled"])
            self.assertEqual(status["settings"]["branch"], "release")
            self.assertEqual(status["settings"]["check_interval_hours"], 12)
            self.assertFalse(status["settings"]["auto_restart"])
            for op in ("run", "rollback", "settings"):
                self.assertEqual((await client.post(route+op)).status, 400)
            for body in ({"enabled":"false"}, {"check_interval_hours":0}, {"github_token":False},
                         {"restart_command":"unused"}, {"repo_url":"https://other.invalid/o/r"}):
                self.assertEqual((await client.post(route+"settings", json=body)).status, 400)
            self.assertEqual((await client.post(route+"run", json={"apply_deploy":"false","expected_sha":"a"})).status, 400)
            self.assertEqual(
                (await client.post(route+"run", json={"apply_deploy":True,"expected_sha":"a","prefer_upstream_on_conflict":"yes"})).status,
                400,
            )
            self.assertEqual(
                (await client.post(route+"run", json={"apply_deploy":True,"expected_sha":"a","push_to_github":"yes"})).status,
                400,
            )
            self.assertEqual(
                (await client.post(route+"run", json={"apply_deploy":True,"expected_sha":"a","conflict_strategy":"invalid"})).status,
                400,
            )
            self.assertEqual(
                (await client.post(route+"run", json={"apply_deploy":True,"expected_sha":"a","sync_remote_to_local":"yes"})).status,
                400,
            )
            self.assertEqual(
                (await client.post(route+"run", json={"apply_deploy":True,"expected_sha":"a","sync_remote_to_local":True,"prefer_upstream_on_conflict":True})).status,
                400,
            )
            self.assertEqual(
                (await client.post(route+"run", json={"apply_deploy":True,"expected_sha":"a","conflict_strategy":"prefer_local"})).status,
                400,
            )
            self.assertFalse((await (await client.post(route+"check")).json())["ok"])
            resp = await client.post(route+"settings", json={"enabled":True, "sync_mode":"manual"})
            self.assertTrue((await resp.json())["status"]["enabled"])
            self.assertFalse(await hub._maybe_auto_check_repo_update(now_ts=5000))

    async def test_primary_repo_default_and_restart_pending_local_priority_sync_guard(self):
        hub = self.make_hub()
        status = hub.get_self_updater_status()
        self.assertEqual(status["settings"]["repo_url"], "https://github.com/lijial74-sudo/-.git")
        self.assertEqual(status["settings"]["branch"], "main")
        self.assertTrue(status["is_primary_repo"])

        # 模拟刚部署完尚未重启（last_deployed_at > _started_at），同版本存在受管文件差异
        updater = hub.self_updater
        updater.allow_local_repos = True
        updater._state.update(
            status="local_ahead",
            last_remote_sha="abc12345" * 5,
            remote_version=status["local_version"],
            last_deployed_at=updater._started_at + 10.0,
            ahead_count=1,
            behind_count=1,
            local_changed_files=["dafeiyu_lite/bot.py"],
            remote_diff_files=["dafeiyu_lite/bot.py"],
            remote_diff_count=1,
        )
        snap = hub.get_self_updater_status()
        self.assertTrue(snap["restart_pending"])
        self.assertTrue(snap["same_version_code_diff"])
        self.assertTrue(snap["local_priority_sync_available"])

        # 入站部署仍被 restart_pending 严格拦截
        blocked_inbound = hub.trigger_self_update(
            apply_deploy=True, expected_sha="abc12345" * 5,
        )
        self.assertFalse(blocked_inbound["ok"])
        self.assertIn("尚未完成重启", blocked_inbound["error"])

        # 显式同版本本地优先出站同步在非异常状态允许发起
        with patch.object(updater, "start_background_update", return_value={"ok": True, "started": True}) as start:
            ok_sync = hub.trigger_self_update(
                apply_deploy=True, expected_sha="abc12345" * 5, sync_remote_to_local=True,
            )
            self.assertTrue(ok_sync["ok"], ok_sync)
            self.assertTrue(start.call_args.kwargs["sync_remote_to_local"])
            self.assertTrue(start.call_args.kwargs["push_to_github"])
            self.assertEqual(start.call_args.kwargs["conflict_strategy"], "prefer_local")

        # 若处于 restart_failed / rollback_failed 异常态，连本地优先同步也必须拦截
        updater._state["status"] = "restart_failed"
        blocked_failed = hub.trigger_self_update(
            apply_deploy=True, expected_sha="abc12345" * 5, sync_remote_to_local=True,
        )
        self.assertFalse(blocked_failed["ok"])
        self.assertIn("异常", blocked_failed["error"])

    async def test_schedule_respects_idle_mode_and_restart_checks(self):
        hub = self.make_hub()
        updater = hub.self_updater
        updater._state.update(last_remote_sha="sample", behind_count=1)
        with patch.object(updater, "check_updates", new=AsyncMock(return_value={"ok":True, "has_update":True})) as check, \
                patch.object(updater, "start_background_update") as start:
            async with hub.limiter.lock:
                self.assertFalse(await hub._maybe_auto_check_repo_update(now_ts=7000))
            check.assert_not_awaited()
            with patch.object(updater, "_auto_deploy_blocker", return_value="no service"):
                self.assertTrue(await hub._maybe_auto_check_repo_update(now_ts=8000))
                start.assert_not_called()
            hub.save_updater_settings({"sync_mode":"confirm"})
            self.assertTrue(await hub._maybe_auto_check_repo_update(now_ts=9000))
            self.assertFalse(start.call_args.kwargs["apply_deploy"])
            hub.save_updater_settings({"sync_mode":"auto"})
            with patch.object(updater, "_auto_deploy_blocker", return_value=""):
                self.assertTrue(await hub._maybe_auto_check_repo_update(now_ts=10000))
                self.assertTrue(start.call_args.kwargs["apply_deploy"])
                self.assertEqual(start.call_args.kwargs["expected_sha"], "sample")


if __name__ == "__main__":
    unittest.main()
