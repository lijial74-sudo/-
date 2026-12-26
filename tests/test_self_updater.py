"""GitHub 仓库自动同步、三路合并、模型冲突融合、门禁测试与拓展集成测试。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from dafeiyu_lite.integrations import IntegrationContext, IntegrationHost, IntegrationManager
from dafeiyu_lite.self_updater import (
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
    (author_repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (author_repo / "dafeiyu_lite").mkdir()
    (author_repo / "dafeiyu_lite" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (author_repo / "dafeiyu_lite" / "web_auth.py").write_text("AUTH_REV = 'upstream_v1'\n", encoding="utf-8")
    (author_repo / "dafeiyu_lite" / "feature_mod.py").write_text(
        "def greet():\n    return 'hello v1'\n",
        encoding="utf-8",
    )
    (author_repo / "tests").mkdir()
    (author_repo / "tests" / "test_smoke.py").write_text(
        "import unittest\n"
        "from dafeiyu_lite import feature_mod\n"
        "class SmokeTest(unittest.TestCase):\n"
        "    def test_greet(self):\n"
        "        self.assertTrue(feature_mod.greet())\n",
        encoding="utf-8",
    )
    _git(["add", "-A"], author_repo)
    _git(["commit", "-m", "chore: initial v1.0.0"], author_repo)
    _git(["push", "-u", "origin", "main"], author_repo)

    # 模拟线上目录（无 .git + 独有运行期/私密资产）
    (live_dir / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (live_dir / "dafeiyu_lite").mkdir()
    (live_dir / "dafeiyu_lite" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (live_dir / "dafeiyu_lite" / "web_auth.py").write_text("AUTH_REV = 'live_custom_auth'\n", encoding="utf-8")
    (live_dir / "dafeiyu_lite" / "feature_mod.py").write_text(
        "def greet():\n    return 'hello v1'\n",
        encoding="utf-8",
    )
    (live_dir / "tests").mkdir()
    (live_dir / "tests" / "test_smoke.py").write_text(
        (author_repo / "tests" / "test_smoke.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (live_dir / "runtime").mkdir()
    (live_dir / "runtime" / "dafeiyu_lite.sqlite3").write_text("SECRET_DB_CONTENT", encoding="utf-8")
    (live_dir / "data" / "stickers").mkdir(parents=True)
    (live_dir / "data" / "stickers" / "fish.gif").write_bytes(b"GIF89a-protected")
    (live_dir / "data" / "persona_v2.md").write_text("LIVE_CUSTOM_PERSONA", encoding="utf-8")
    (live_dir / ".env").write_text("QQ_APP_SECRET=do_not_touch\n", encoding="utf-8")
    return bare_repo, author_repo, live_dir


class SelfUpdaterUnitTests(unittest.TestCase):
    def test_normalize_repo_and_branch_and_protection(self) -> None:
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

            # 上游新增功能并修改 web_auth.py（线上应保护不覆盖）
            (author_repo / "VERSION").write_text("1.1.0\n", encoding="utf-8")
            (author_repo / "dafeiyu_lite" / "__init__.py").write_text('__version__ = "1.1.0"\n', encoding="utf-8")
            (author_repo / "dafeiyu_lite" / "web_auth.py").write_text("AUTH_REV = 'upstream_v2_should_not_overwrite'\n", encoding="utf-8")
            (author_repo / "dafeiyu_lite" / "new_upstream_feature.py").write_text(
                "def magic():\n    return 42\n",
                encoding="utf-8",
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
            (live_dir / "dafeiyu_lite" / "feature_mod.py").write_text(
                "def greet():\n    return 'hello local custom'\n\ndef local_only():\n    return 'kept'\n",
                encoding="utf-8",
            )

            # 上游修改同一文件的同一区域并新增测试断言
            (author_repo / "VERSION").write_text("1.2.0\n", encoding="utf-8")
            (author_repo / "dafeiyu_lite" / "__init__.py").write_text('__version__ = "1.2.0"\n', encoding="utf-8")
            (author_repo / "dafeiyu_lite" / "feature_mod.py").write_text(
                "def greet():\n    return 'hello upstream v2'\n\ndef upstream_only():\n    return 'new_feat'\n",
                encoding="utf-8",
            )
            (author_repo / "tests" / "test_smoke.py").write_text(
                "import unittest\n"
                "from dafeiyu_lite import feature_mod\n"
                "class SmokeTest(unittest.TestCase):\n"
                "    def test_both(self):\n"
                "        self.assertEqual(feature_mod.upstream_only(), 'new_feat')\n",
                encoding="utf-8",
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

    def test_plugin_catalog_install_and_owner_permission(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfy-upd-plugin-") as td:
            base = Path(td)
            bare_repo, _author_repo, live_dir = _init_sample_upstream_and_live(base)
            updater = SelfUpdater(
                app_root=live_dir,
                runtime_dir=live_dir / "runtime",
                allow_local_repos=True,
            )
            mgr = IntegrationManager(
                base / "integrations.json",
                base / "integration_secrets.json",
                plugins_dir=base / "plugins",
                extensions_local_dir=REPO_ROOT / "extensions",
                catalog_url="",
                host=IntegrationHost(get_self_updater=lambda: updater),
            )
            res = asyncio.run(mgr.install_catalog_plugin("repo_auto_updater"))
            self.assertEqual(res["item"]["service_id"], "repo_auto_updater")
            self.assertTrue(res["item"]["enabled"])

            mgr.update_service(
                "repo_auto_updater",
                config_updates={"repo_url": str(bare_repo), "branch": "main", "auto_restart": "false"},
            )

            # 非主人禁止触发 check_updates / sync_and_deploy
            guest_ctx = IntegrationContext(scope_type="group", scope_key="group:g1", is_owner=False, sender_label="群友")
            denied = asyncio.run(mgr.execute_op({"service": "repo_auto_updater", "action": "check_updates", "params": {}}, guest_ctx))
            self.assertIsNotNone(denied)
            self.assertFalse(denied.ok)
            self.assertEqual(denied.error, "owner_only")

            # 主人可以正常触发检查
            owner_ctx = IntegrationContext(scope_type="private", scope_key="private:me", is_owner=True, sender_label="主人")
            allowed = asyncio.run(mgr.execute_op({"service": "repo_auto_updater", "action": "check_updates", "params": {}}, owner_ctx))
            self.assertIsNotNone(allowed)
            self.assertTrue(allowed.ok, allowed)
            self.assertIn("已是最新", allowed.summary)


if __name__ == "__main__":
    unittest.main()
