"""记忆系统多格式导出、SQLite 在线热备、服务端紧凑自动快照与安全导入还原单元测试。"""

from __future__ import annotations

import asyncio
from contextlib import closing
import datetime as dt
import gzip
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.memory_backup import (
    MemoryBackupManager,
    create_sqlite_hot_backup,
    export_memory_bundle,
    parse_backup_bytes,
    render_memory_markdown,
    restore_memory_bundle,
)
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.storage import LiteStore
from dafeiyu_lite.webui import WebUIServer


class MemoryBackupTests(unittest.TestCase):
    def test_export_markdown_sqlite_and_lossless_merge_replace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_store = LiteStore(tdir / "src.sqlite3")
            src_store.add_memory(
                "private:owner",
                "主人阳历生日是8月12日",
                source="manual",
                pinned=True,
                tier=1,
                importance=10,
                subject="主人",
                trigger_tags="生日,庆生",
                tier_locked=True,
            )
            src_store.add_memory(
                "private:owner",
                "平时喜欢喝无糖冰美式",
                source="learned",
                tier=2,
                importance=6,
                subject="主人",
            )
            src_store.add_memory(
                "group:g1",
                "群里经常讨论开源本地大模型",
                source="learned",
                tier=3,
                importance=3,
                subject="群友",
            )
            src_store.upsert_special_day(
                name="主人生日",
                calendar="solar",
                month=8,
                day=12,
                scope_key="private:owner",
                greeting_hint="祝生日快乐",
            )
            src_store.save_session_summary(
                "private:owner",
                summary="之前聊了本地部署和耳机选购。",
                last_turn_id=5,
                turns_compacted=5,
            )
            src_store.append_turn("private:owner", role="user", sender_id="u1", sender_label="主人", content="今天天气不错")

            # 1) 全量 JSON 导出（附带历史对话）与单作用域导出
            bundle_all = export_memory_bundle(src_store, include_turns=True)
            self.assertEqual(bundle_all["counts"]["memories"], 3)
            self.assertEqual(bundle_all["counts"]["special_days"], 1)
            self.assertEqual(bundle_all["counts"]["session_summaries"], 1)
            self.assertEqual(bundle_all["counts"]["turns"], 1)
            self.assertTrue(bool(bundle_all["sha256"]))

            bundle_priv = export_memory_bundle(src_store, scope_key="private:owner", include_turns=False)
            self.assertEqual(bundle_priv["counts"]["memories"], 2)
            self.assertEqual(bundle_priv["counts"]["turns"], 0)

            # 2) Markdown 手账渲染
            md = render_memory_markdown(bundle_all)
            self.assertIn("Mythos 核心常驻", md)
            self.assertIn("主人阳历生日是8月12日", md)
            self.assertIn("主人生日", md)
            self.assertIn("之前聊了本地部署和耳机选购", md)

            # 3) SQLite 在线热备可直接打开读取
            hot_bak = tdir / "hot_backup.sqlite3"
            size = create_sqlite_hot_backup(tdir / "src.sqlite3", hot_bak)
            self.assertGreater(size, 0)
            with closing(sqlite3.connect(hot_bak)) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
                self.assertEqual(cnt, 3)

            # 4) 跨库安全合并导入（验证元数据无损保留 + FTS5 立即可搜 + 重复导入自动去重）
            dst_store = LiteStore(tdir / "dst.sqlite3")
            dst_store.add_memory("private:owner", "目标库原有的记忆", source="manual", tier=2, importance=5)
            r1 = restore_memory_bundle(dst_store, bundle_all, mode="merge", restore_turns=True)
            self.assertEqual(r1["memories_imported"], 3)
            self.assertEqual(r1["special_days_imported"], 1)
            self.assertEqual(r1["summaries_restored"], 1)
            self.assertEqual(r1["turns_imported"], 1)

            # FTS5 索引已同步重建
            hits = dst_store.search_memories("private:owner", "无糖冰美式", limit=5)
            self.assertTrue(any("无糖冰美式" in h.content for h in hits))
            pins = dst_store.list_pinned_memories("private:owner")
            self.assertEqual(len(pins), 1)
            self.assertEqual(pins[0].trigger_tags, "生日,庆生")
            self.assertTrue(pins[0].tier_locked)

            # 再次 merge 导入全部跳过重复
            r2 = restore_memory_bundle(dst_store, bundle_all, mode="merge", restore_turns=True)
            self.assertEqual(r2["memories_imported"], 0)
            self.assertEqual(r2["memories_skipped"], 3)

            # 5) replace 精准覆盖单作用域（不破坏其他作用域）
            r3 = restore_memory_bundle(dst_store, bundle_priv, mode="replace", target_scope="private:owner")
            self.assertEqual(r3["memories_imported"], 2)
            priv_mems = dst_store.list_memories("private:owner")
            self.assertEqual(len(priv_mems), 2)
            self.assertFalse(any("目标库原有" in m.content for m in priv_mems))
            self.assertEqual(len(dst_store.list_memories("group:g1")), 1)

    def test_auto_snapshot_retention_cap_and_daily_due(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            store = LiteStore(tdir / "auto.sqlite3")
            store.add_memory("private:owner", "每天自动备份测试记忆", source="manual")
            mgr = MemoryBackupManager(tdir / "backups", max_auto_keep=2)

            d1 = dt.datetime(2026, 12, 24, 4, 0, tzinfo=dt.timezone.utc)
            self.assertTrue(mgr.is_daily_auto_backup_due(now_utc=d1))
            mgr.create_snapshot(store, kind="auto", now_utc=d1)
            self.assertFalse(mgr.is_daily_auto_backup_due(now_utc=d1))

            # 连续创建 4 份每日自动备份 -> 严格只留最新 2 份，绝不挤占磁盘
            for day_offset in (1, 2, 3):
                d_next = d1 + dt.timedelta(days=day_offset)
                self.assertTrue(mgr.is_daily_auto_backup_due(now_utc=d_next))
                mgr.create_snapshot(store, kind="auto", now_utc=d_next)

            snaps = mgr.list_snapshots()
            auto_snaps = [s for s in snaps if s["kind"] == "auto"]
            self.assertEqual(len(auto_snaps), 2)
            # 调小上限为 1 份时立即自动清理到 1 份
            mgr.set_max_auto_keep(1)
            self.assertEqual(len([s for s in mgr.list_snapshots() if s["kind"] == "auto"]), 1)

            # 非法路径穿越拦截
            with self.assertRaises(ValueError):
                mgr.safe_path("../evil.json.gz")

    def test_webui_export_import_and_snapshot_endpoints(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(
                    runtime_dir=rt,
                    db_path=rt / "mem.sqlite3",
                    settings_path=rt / "settings.json",
                )
                hub = RuntimeHub(cfg, load_persisted=False)
                hub.store.add_memory("private:owner", "主人在常州喜欢吃炒饭", source="manual", tier=2, importance=6)
                ui = WebUIServer(hub)

                async with TestClient(TestServer(ui.app)) as client:
                    # 1) 导出 JSON / Markdown / SQLite
                    r_json = await client.get("/api/memories/export?format=json&scope=all")
                    self.assertEqual(r_json.status, 200)
                    self.assertIn("attachment;", r_json.headers.get("Content-Disposition", ""))
                    exported_bytes = await r_json.read()
                    parsed = parse_backup_bytes(exported_bytes)
                    self.assertEqual(parsed["counts"]["memories"], 1)

                    r_md = await client.get("/api/memories/export?format=md&scope=all")
                    self.assertEqual(r_md.status, 200)
                    self.assertIn("常州喜欢吃炒饭", await r_md.text())

                    r_db = await client.get("/api/memories/export?format=sqlite")
                    self.assertEqual(r_db.status, 200)
                    db_bytes = await r_db.read()
                    self.assertTrue(db_bytes.startswith(b"SQLite format 3\x00"))

                    # 2) 创建服务端快照 + 修改策略 + 下载 + 覆盖还原（自动拍 pre_restore 保护）
                    r_cfg = await client.post("/api/memories/backups/settings", json={"auto_enabled": True, "auto_keep": 2})
                    self.assertEqual(r_cfg.status, 200)
                    self.assertEqual((await r_cfg.json())["auto_keep"], 2)

                    r_create = await client.post("/api/memories/backups", json={"scope_key": ""})
                    self.assertEqual(r_create.status, 200)
                    snap_name = (await r_create.json())["snapshot"]["name"]

                    r_dl = await client.get(f"/api/memories/backups/{snap_name}/download")
                    self.assertEqual(r_dl.status, 200)
                    dl_bytes = await r_dl.read()
                    self.assertEqual(parse_backup_bytes(dl_bytes)["counts"]["memories"], 1)

                    # 3) 通过 multipart 上传 .json.gz 导入新记忆并验证自动生成 pre_restore 保护快照
                    new_bundle = json.loads(exported_bytes.decode("utf-8"))
                    new_bundle.pop("sha256")  # 手工编辑的无校验和导入包，带旧校验和的篡改文件应被拒绝。
                    new_bundle["memories"].append(
                        {
                            "scope_key": "private:owner",
                            "content": "从外部导入的一条全新记忆",
                            "tier": 1,
                            "pinned": True,
                            "importance": 10,
                            "source": "manual",
                            "status": "active",
                        }
                    )
                    gz_upload = gzip.compress(json.dumps(new_bundle, ensure_ascii=False).encode("utf-8"))
                    form = FormData()
                    form.add_field("file", gz_upload, filename="import_test.json.gz", content_type="application/gzip")
                    form.add_field("mode", "merge")
                    r_imp = await client.post("/api/memories/import", data=form)
                    self.assertEqual(r_imp.status, 200)
                    d_imp = await r_imp.json()
                    self.assertTrue(d_imp["ok"])
                    self.assertEqual(d_imp["result"]["memories_imported"], 1)
                    self.assertEqual(d_imp["result"]["memories_skipped"], 1)
                    self.assertTrue(d_imp["result"]["pre_restore_backup"].startswith("mem_pre_restore_"))

                    # 4) 从原快照覆盖还原，确认能回退到只有最初 1 条记忆
                    r_res = await client.post(
                        f"/api/memories/backups/{snap_name}/restore",
                        json={"mode": "replace", "target_scope": "private:owner"},
                    )
                    self.assertEqual(r_res.status, 200)
                    self.assertEqual(len(hub.store.list_memories("private:owner")), 1)

                    # 5) 删除快照
                    r_del = await client.delete(f"/api/memories/backups/{snap_name}")
                    self.assertEqual(r_del.status, 200)
                    self.assertTrue((await r_del.json())["ok"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
