"""记忆系统多格式导出、SQLite 在线热备、服务端紧凑快照与安全还原引擎（零外部依赖）。"""

from __future__ import annotations

from contextlib import closing
import datetime as dt
import gzip
import hashlib
import io
import math
import json
from pathlib import Path
import re
import sqlite3
import time
import zlib
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .companionship import CALENDAR_KEY, restore_dates, validate_dates
from .memory_cues import safe_detail
from .storage import LiteStore, _tokenize_zh


SCHEMA_VERSION = 1
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
MAX_BACKUP_BYTES = 24 * 1024 * 1024
_MAX_ROWS = 100_000
_SIZE_ERROR = "记忆包解压后不可超过 24 MiB，请缩小范围或使用 SQLite 全库备份"
_SAFE_SNAPSHOT_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json(?:\.gz)?$")
_VALID_KINDS = ("auto", "manual", "pre_restore")
_TIER_NAMES = {1: "Mythos 核心常驻", 2: "Opus 长期主力", 3: "Sonnet 日常细节"}
_MAX_MANUAL_KEEP = 3
_MAX_PRE_RESTORE_KEEP = 2


def _safe_zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or "").strip() or "Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Shanghai")


def _fmt_ts(ts: float, tz_name: str = "Asia/Shanghai") -> str:
    if not ts:
        return ""
    try:
        return dt.datetime.fromtimestamp(float(ts), tz=_safe_zone(tz_name)).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return ""


def _compute_checksum(payload: dict[str, Any]) -> str:
    core = {
        "schema_version": payload.get("schema_version", SCHEMA_VERSION),
        "memories": payload.get("memories", []),
        "special_days": payload.get("special_days", []),
        "session_summaries": payload.get("session_summaries", []),
        "turns": payload.get("turns", []),
    }
    if "companion_dates" in payload:
        core["companion_dates"] = payload["companion_dates"]
    digest = hashlib.sha256()
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":")).iterencode(core):
        piece = chunk.encode("utf-8")
        size += len(piece)
        if size > MAX_BACKUP_BYTES:
            raise ValueError(_SIZE_ERROR)
        digest.update(piece)
    return digest.hexdigest()


def export_memory_bundle(
    store: LiteStore,
    *,
    scope_key: str = "",
    include_inactive: bool = True,
    include_turns: bool = False,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """无损导出长期记忆、特殊纪念日、窗口前情提要及可选历史对话为标准结构化 JSON 字典。"""
    clean_scope = (scope_key or "").strip()
    if clean_scope.lower() == "all":
        clean_scope = ""

    with closing(store._connect()) as db:
        # 多张表和陪伴日期读取使用一致的快照。大库在分配历史记录列表前先估算体积。
        db.execute("BEGIN")
        if include_turns:
            sql = "SELECT count(*), coalesce(sum(length(CAST(content AS BLOB)) + 148),0) FROM turns"
            if clean_scope:
                count, estimate = db.execute(sql + " WHERE scope_key=?", (clean_scope,)).fetchone()
            else:
                count, estimate = db.execute(sql).fetchone()
            if count > _MAX_ROWS or estimate > MAX_BACKUP_BYTES:
                raise ValueError(_SIZE_ERROR)
        calendar = None if clean_scope else db.execute(
            "SELECT value FROM kv_state WHERE key=?", (CALENDAR_KEY,)
        ).fetchone()
        if clean_scope:
            mem_sql = (
                "SELECT scope_key, source, category, content, status, pinned, trigger_tags, "
                "tier, importance, subject, recall_count, last_recalled_at, pending_mythos, tier_locked, "
                "created_at, updated_at FROM memories WHERE scope_key = ?"
            )
            mem_params: list[Any] = [clean_scope]
        else:
            mem_sql = (
                "SELECT scope_key, source, category, content, status, pinned, trigger_tags, "
                "tier, importance, subject, recall_count, last_recalled_at, pending_mythos, tier_locked, "
                "created_at, updated_at FROM memories WHERE 1=1"
            )
            mem_params = []
        if not include_inactive:
            mem_sql += " AND status = 'active'"
        mem_sql += " ORDER BY scope_key ASC, tier ASC, pinned DESC, importance DESC, id ASC"
        mem_rows = db.execute(mem_sql, mem_params).fetchall()

        memories = [
            {
                "scope_key": str(r["scope_key"]),
                "source": str(r["source"] or "manual"),
                "category": str(r["category"] or ""),
                "content": str(r["content"]),
                "status": str(r["status"] or "active"),
                "pinned": bool(r["pinned"]),
                "trigger_tags": str(r["trigger_tags"] or ""),
                "tier": int(r["tier"] if r["tier"] is not None else 2),
                "importance": int(r["importance"] if r["importance"] is not None else 5),
                "subject": str(r["subject"] or ""),
                "recall_count": int(r["recall_count"] or 0),
                "last_recalled_at": float(r["last_recalled_at"] or 0.0),
                "pending_mythos": bool(r["pending_mythos"]),
                "tier_locked": bool(r["tier_locked"]),
                "created_at": float(r["created_at"] or 0.0),
                "updated_at": float(r["updated_at"] or 0.0),
            }
            for r in mem_rows
        ]

        if clean_scope:
            sd_rows = db.execute(
                "SELECT scope_key, name, calendar, month, day, year, greeting_hint, note, source, enabled, "
                "created_at, updated_at FROM special_days WHERE scope_key IN ('', ?) ORDER BY month ASC, day ASC, id ASC",
                (clean_scope,),
            ).fetchall()
        else:
            sd_rows = db.execute(
                "SELECT scope_key, name, calendar, month, day, year, greeting_hint, note, source, enabled, "
                "created_at, updated_at FROM special_days ORDER BY scope_key ASC, month ASC, day ASC, id ASC"
            ).fetchall()
        special_days = [
            {
                "scope_key": str(r["scope_key"] or ""),
                "name": str(r["name"]),
                "calendar": str(r["calendar"] or "solar"),
                "month": int(r["month"]),
                "day": int(r["day"]),
                "year": int(r["year"]) if r["year"] is not None else None,
                "greeting_hint": str(r["greeting_hint"] or ""),
                "note": str(r["note"] or ""),
                "source": str(r["source"] or "manual"),
                "enabled": bool(r["enabled"]),
                "created_at": float(r["created_at"] or 0.0),
                "updated_at": float(r["updated_at"] or 0.0),
            }
            for r in sd_rows
        ]

        if clean_scope:
            sum_rows = db.execute(
                "SELECT scope_key, summary, last_turn_id, turns_compacted, window_started_at, compacted_at, cooled, updated_at "
                "FROM session_summaries WHERE scope_key = ?",
                (clean_scope,),
            ).fetchall()
        else:
            sum_rows = db.execute(
                "SELECT scope_key, summary, last_turn_id, turns_compacted, window_started_at, compacted_at, cooled, updated_at "
                "FROM session_summaries ORDER BY scope_key ASC"
            ).fetchall()
        session_summaries = [
            {
                "scope_key": str(r["scope_key"]),
                "summary": str(r["summary"] or ""),
                "last_turn_id": int(r["last_turn_id"] or 0),
                "turns_compacted": int(r["turns_compacted"] or 0),
                "window_started_at": float(r["window_started_at"] or 0.0),
                "compacted_at": float(r["compacted_at"] or 0.0),
                "cooled": bool(r["cooled"]),
                "updated_at": float(r["updated_at"] or 0.0),
            }
            for r in sum_rows
            if str(r["summary"] or "").strip()
        ]

        turns: list[dict[str, Any]] = []
        if include_turns:
            if clean_scope:
                t_rows = db.execute(
                    "SELECT id, scope_key, role, sender_id, sender_label, msg_id, reply_to_msg_id, "
                    "content, image_note, media_files, sticker, created_at, exclude_recall "
                    "FROM turns WHERE scope_key = ? ORDER BY id ASC",
                    (clean_scope,),
                ).fetchall()
            else:
                t_rows = db.execute(
                    "SELECT id, scope_key, role, sender_id, sender_label, msg_id, reply_to_msg_id, "
                    "content, image_note, media_files, sticker, created_at, exclude_recall "
                    "FROM turns ORDER BY scope_key ASC, id ASC"
                ).fetchall()
            turns = [
                {
                    "scope_key": str(r["scope_key"]),
                    "id": int(r["id"]),
                    "role": str(r["role"]),
                    "sender_id": str(r["sender_id"] or ""),
                    "sender_label": str(r["sender_label"] or ""),
                    "msg_id": str(r["msg_id"] or ""),
                    "reply_to_msg_id": str(r["reply_to_msg_id"] or ""),
                    "content": str(r["content"] or ""),
                    "image_note": str(r["image_note"] or ""),
                    "media_files": str(r["media_files"] or ""),
                    "exclude_recall": bool(r["exclude_recall"]),
                    "sticker": str(r["sticker"] or ""),
                    "created_at": float(r["created_at"] or 0.0),
                }
                for r in t_rows
            ]

    now_dt = dt.datetime.now(tz=_safe_zone(tz_name))
    active_count = sum(1 for m in memories if m["status"] == "active")
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "app_version": __version__,
        "exported_at": now_dt.isoformat(timespec="seconds"),
        "exported_ts": round(now_dt.timestamp(), 3),
        "scope_filter": clean_scope or "all",
        "include_inactive": bool(include_inactive),
        "include_turns": bool(include_turns),
        "counts": {
            "memories": len(memories),
            "active_memories": active_count,
            "special_days": len(special_days),
            "session_summaries": len(session_summaries),
            "turns": len(turns),
        },
        "memories": memories,
        "special_days": special_days,
        "session_summaries": session_summaries,
        "turns": turns,
    }
    if calendar:
        payload["companion_dates"] = json.loads(calendar[0])
    payload["sha256"] = _compute_checksum(payload)
    return payload


def render_memory_markdown(payload: dict[str, Any], *, tz_name: str = "Asia/Shanghai") -> str:
    """将结构化备份渲染为清晰易读、可直接导入 Obsidian / Notion 的 Markdown 手账。"""
    counts = payload.get("counts") or {}
    lines: list[str] = [
        "# 大肥鱼记忆手账导出",
        "",
        f"- **导出时间**：{payload.get('exported_at') or ''}",
        f"- **导出范围**：`{payload.get('scope_filter') or 'all'}`",
        f"- **版本**：`v{payload.get('app_version') or __version__}`",
        f"- **统计**：活跃记忆 {counts.get('active_memories', 0)} 条（总计 {counts.get('memories', 0)} 条）"
        f" · 特殊日子 {counts.get('special_days', 0)} 条 · 滚动摘要 {counts.get('session_summaries', 0)} 份",
        "",
    ]

    by_scope: dict[str, list[dict[str, Any]]] = {}
    for m in payload.get("memories") or []:
        by_scope.setdefault(str(m.get("scope_key") or "unknown"), []).append(m)

    for scope_key in sorted(by_scope):
        items = by_scope[scope_key]
        active = [m for m in items if m.get("status", "active") == "active"]
        inactive = [m for m in items if m.get("status", "active") != "active"]
        lines.append(f"## 作用域：`{scope_key}`（活跃 {len(active)} 条）")
        lines.append("")
        for tier_val in (1, 2, 3):
            tier_items = [m for m in active if int(m.get("tier") or 2) == tier_val]
            if not tier_items:
                continue
            lines.append(f"### {_TIER_NAMES[tier_val]}（{len(tier_items)}）")
            lines.append("")
            for m in tier_items:
                meta: list[str] = [f"★{int(m.get('importance') or 5)}"]
                if m.get("subject"):
                    meta.append(f"@{m['subject']}")
                if m.get("source"):
                    meta.append(str(m["source"]))
                if m.get("trigger_tags"):
                    meta.append(f"触发:{m['trigger_tags']}")
                ts_str = _fmt_ts(float(m.get("updated_at") or m.get("created_at") or 0.0), tz_name)
                if ts_str:
                    meta.append(ts_str)
                lines.append(f"- {m.get('content', '')}  `{' · '.join(meta)}`")
            lines.append("")
        if inactive:
            lines.append(f"### 历史归档 / 已更替（{len(inactive)}）")
            lines.append("")
            for m in inactive:
                lines.append(f"- [{m.get('status', 'archived')}] {m.get('content', '')}")
            lines.append("")

    special_days = payload.get("special_days") or []
    if special_days:
        lines.append(f"## 特殊日子与生日（{len(special_days)}）")
        lines.append("")
        for sd in special_days:
            cal_lbl = "农历" if sd.get("calendar") == "lunar" else "公历"
            scope_lbl = sd.get("scope_key") or "全局"
            hint = f" — {sd['greeting_hint']}" if sd.get("greeting_hint") else ""
            lines.append(
                f"- **{sd.get('name', '')}**（{cal_lbl} {sd.get('month')}月{sd.get('day')}日 · `{scope_lbl}`）{hint}"
            )
        lines.append("")

    summaries = payload.get("session_summaries") or []
    if summaries:
        lines.append(f"## 长窗口前情提要（{len(summaries)}）")
        lines.append("")
        for sm in summaries:
            lines.append(f"### `{sm.get('scope_key', '')}`")
            lines.append("")
            lines.append(str(sm.get("summary") or "").strip())
            lines.append("")

    turns = payload.get("turns") or []
    if turns:
        lines.append(f"## 历史聊天记录（{len(turns)} 条）")
        lines.append("")
        for t in turns:
            ts_str = _fmt_ts(float(t.get("created_at") or 0.0), tz_name)
            who = t.get("sender_label") or t.get("role") or ""
            stk = f" [表情包:{t['sticker']}]" if t.get("sticker") else ""
            lines.append(f"- `{ts_str}` **{who}**（`{t.get('scope_key', '')}`）：{t.get('content', '')}{stk}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def create_sqlite_hot_backup(db_path: Path, dest_path: Path, *, timeout: float = 30.0) -> int:
    """在线备份到同目录临时文件。即使源库繁忙或中途失败也保留已有备份。"""
    src, dst = Path(db_path), Path(dest_path)
    if not src.is_file() or dst.resolve() == src.resolve() or dst.is_symlink():
        raise ValueError("备份源或目标路径无效")
    dst.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout

    def check_deadline(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("数据库备份超时，请稍后重试")

    with NamedTemporaryFile(dir=dst.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        with closing(sqlite3.connect(src, timeout=0.5)) as source, closing(sqlite3.connect(temp)) as out:
            source.backup(out, pages=256, progress=check_deadline, sleep=0.05)
        temp.replace(dst)
        return dst.stat().st_size
    finally:
        temp.unlink(missing_ok=True)


def _validate_bundle(obj: dict) -> None:
    if not isinstance(obj, dict) or not isinstance(obj.get("memories"), list):
        raise ValueError("备份文件缺少有效的 memories 列表字段")
    if obj.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
        raise ValueError("不支持的记忆备份格式版本")
    if "sha256" in obj and obj["sha256"] != _compute_checksum(obj):
        raise ValueError("记忆备份校验失败，文件可能已损坏或被修改")
    count = 0
    for key in ("memories", "session_summaries", "special_days", "turns"):
        records = obj.get(key, [])
        if not isinstance(records, list):
            raise ValueError("备份中的记录列表格式错误")
        count += len(records)
        if count > _MAX_ROWS:
            raise ValueError("备份记录过多，请按会话导入")
        for item in records:
            if not isinstance(item, dict):
                raise ValueError("备份中的记录格式错误")
            sk = item.get("scope_key", "")
            if not isinstance(sk, str) or len(sk) > 256 or (key != "special_days" and not sk.strip()):
                raise ValueError("备份中的会话范围无效")
            if key == "memories" and (not isinstance(item.get("content"), str) or not item["content"].strip()
                                      or item.get("status", "active") not in ("active", "archived", "superseded")):
                raise ValueError("备份中的记忆内容或状态无效")
            if key == "turns" and (item.get("role") not in ("user", "assistant")
                                   or not isinstance(item.get("content"), str)):
                raise ValueError("备份中的对话格式错误")
            if key == "session_summaries" and (not isinstance(item.get("summary"), str)
                                               or not item["summary"].strip()):
                raise ValueError("备份中的会话摘要无效")
            if key == "special_days":
                try:
                    cal = item.get("calendar", "solar")
                    if not str(item.get("name") or "").strip() or cal not in ("solar", "lunar"):
                        raise ValueError
                    month, day = int(item["month"]), int(item["day"])
                    if cal == "solar":
                        dt.date(int(item.get("year") or 2000), month, day)
                    elif not (1 <= month <= 12 and 1 <= day <= 30):
                        raise ValueError
                except (KeyError, TypeError, ValueError, OverflowError):
                    raise ValueError("备份中的纪念日格式错误") from None
            for k in ("created_at", "updated_at", "last_recalled_at", "window_started_at", "compacted_at"):
                if k in item:
                    value = item[k]
                    if (type(value) not in (float, int) or not 0 <= value <= 253402214400
                            or not math.isfinite(value)):
                        raise ValueError("备份中的时间无效")
            for k in ("tier", "importance", "recall_count", "id", "last_turn_id", "turns_compacted", "year"):
                if item.get(k) is not None and (type(item[k]) is not int or not 0 <= item[k] < 2**63):
                    raise ValueError("备份中的数字字段无效")
            for k in ("pinned", "tier_locked", "pending_mythos", "enabled", "cooled", "exclude_recall"):
                if k in item and item[k] not in (True, False):
                    raise ValueError("备份中的开关字段无效")
            if any(isinstance(v, (list, dict)) for v in item.values()):
                raise ValueError("备份记录不能嵌套其他对象")
            # 超长单条记忆切分为中文双字词元时，可能远超压缩包本身的内存开销。
            if key == "memories" and len(item["content"]) > 16384:
                raise ValueError("单条记忆超过 16384 字，请拆分后导入")
    if "companion_dates" in obj:
        # 按最早进入明天的时区做结构预检，实际恢复时再按主人时区检查。
        validate_dates(obj["companion_dates"], dt.datetime.now(dt.timezone(dt.timedelta(hours=14))).date())


def parse_backup_bytes(raw_bytes: bytes) -> dict[str, Any]:
    """限制解压后的总长度，包括串接的多个 gzip 成员。验证失败不进入还原流程。"""
    if not raw_bytes:
        raise ValueError("备份文件内容为空")
    if len(raw_bytes) > MAX_BACKUP_BYTES:
        raise ValueError(_SIZE_ERROR)
    data = raw_bytes
    if raw_bytes[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as stream:
                data = stream.read(MAX_BACKUP_BYTES + 1)
        except (OSError, EOFError, zlib.error) as err:
            raise ValueError("Gzip 备份不完整或已损坏") from err
    if len(data) > MAX_BACKUP_BYTES:
        raise ValueError(_SIZE_ERROR)
    if data.count(b"{") + data.count(b"[") > _MAX_ROWS * 3:
        raise ValueError("备份包含过多对象，请按会话导入")
    try:
        obj = json.loads(data.decode("utf-8-sig"))
        _validate_bundle(obj)
        return obj
    except (UnicodeError, json.JSONDecodeError, RecursionError, OverflowError) as err:
        raise ValueError("备份 JSON 格式无效") from err


def restore_memory_bundle(
    store: LiteStore,
    payload: dict[str, Any],
    *,
    mode: str = "merge",
    target_scope: str = "",
    restore_turns: bool = False,
    tz_name: str = "Asia/Shanghai",
    before_restore: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """将备份包安全还原至 SQLite 存储（支持 merge 合并去重与 replace 精准覆盖，自动重建 FTS5）。"""
    _validate_bundle(payload)
    clean_mode = (mode or "merge").strip().lower()
    if clean_mode not in ("merge", "replace"):
        raise ValueError(f"不支持的恢复模式：{mode}")
    clean_scope = (target_scope or "").strip()
    if clean_scope.lower() == "all":
        clean_scope = ""

    raw_memories = [m for m in (payload.get("memories") or []) if isinstance(m, dict)]
    raw_special_days = [s for s in (payload.get("special_days") or []) if isinstance(s, dict)]
    raw_summaries = [s for s in (payload.get("session_summaries") or []) if isinstance(s, dict)]
    raw_turns = [t for t in (payload.get("turns") or []) if isinstance(t, dict)] if restore_turns else []

    if clean_scope:
        raw_memories = [m for m in raw_memories if str(m.get("scope_key") or "").strip() == clean_scope]
        raw_special_days = [
            s for s in raw_special_days if str(s.get("scope_key") or "").strip() == clean_scope
        ]
        raw_summaries = [s for s in raw_summaries if str(s.get("scope_key") or "").strip() == clean_scope]
        raw_turns = [t for t in raw_turns if str(t.get("scope_key") or "").strip() == clean_scope]

    mem_scopes = {m["scope_key"].strip() for m in raw_memories}
    turn_scopes = {t["scope_key"].strip() for t in raw_turns}
    summary_scopes = {m["scope_key"].strip() for m in raw_summaries}
    day_scopes = {s.get("scope_key", "").strip() for s in raw_special_days}
    affected_scopes = sorted(mem_scopes | turn_scopes | summary_scopes | day_scopes)
    dates = {}
    if not clean_scope and payload.get("companion_dates"):
        dates = validate_dates(payload["companion_dates"], dt.datetime.now(_safe_zone(tz_name)).date())
    if clean_scope and clean_scope not in affected_scopes:
        raise ValueError("备份中没有所选会话的记录，未修改当前记忆")
    if not affected_scopes and not dates:
        raise ValueError("备份中没有可恢复的记录")

    if before_restore:
        before_restore()
    now_ts = time.time()
    mem_imported = 0
    mem_skipped = 0
    sd_imported = 0
    sd_skipped = 0
    sum_restored = 0
    turns_imported = 0

    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if dates:
            restore_dates(db, dates, merge=clean_mode == "merge")
        if clean_mode == "replace":
            # 每一类数据只覆盖文件里确实包含的会话。保留不在包内的其他群、日期及对话。
            for tables, scopes in (
                (("memories_fts", "consolidation_logs", "memories"), mem_scopes),
                (("session_summaries",), summary_scopes | turn_scopes),
                (("special_days",), day_scopes),
                (("turn_episodes", "ref_index", "turns"), turn_scopes),
            ):
                for table in tables:
                    db.executemany(f"DELETE FROM {table} WHERE scope_key=?", ((sk,) for sk in scopes))

        existing_mem_keys: set[tuple[str, str, str]] = set()
        existing_active_keys: set[tuple[str, str]] = set()
        for row in db.execute("SELECT scope_key, content, status FROM memories").fetchall():
            sk_r = str(row["scope_key"])
            ct_r = str(row["content"]).strip()
            st_r = str(row["status"])
            existing_mem_keys.add((sk_r, ct_r, st_r))
            if st_r == "active":
                existing_active_keys.add((sk_r, ct_r))

        for m in raw_memories:
            sk = str(m.get("scope_key") or "").strip()
            content = str(m.get("content") or "").strip()
            if not sk or not content:
                mem_skipped += 1
                continue
            status = str(m.get("status") or "active").strip().lower()
            if status not in ("active", "superseded", "archived"):
                status = "active"
            if (sk, content, status) in existing_mem_keys or (status == "active" and (sk, content) in existing_active_keys):
                mem_skipped += 1
                continue

            tier_raw = int(m.get("tier") if m.get("tier") is not None else 2)
            tier = tier_raw if tier_raw in (1, 2, 3) else 2
            pinned = 1 if (bool(m.get("pinned")) or tier == 1) else 0
            if pinned:
                tier = 1
            importance = max(1, min(10, int(m.get("importance") if m.get("importance") is not None else (9 if tier == 1 else 5))))
            source = str(m.get("source") or "manual").strip()[:32] or "manual"
            category = str(m.get("category") or "").strip()[:48]
            trigger_tags = str(m.get("trigger_tags") or "").strip()[:200]
            subject = str(m.get("subject") or "").strip()[:40]
            recall_count = max(0, int(m.get("recall_count") or 0))
            last_recalled_at = float(m.get("last_recalled_at") or 0.0)
            pending_mythos = 1 if bool(m.get("pending_mythos")) else 0
            tier_locked = 1 if bool(m.get("tier_locked")) else 0
            created_at = float(m.get("created_at") or now_ts)
            updated_at = float(m.get("updated_at") or created_at)
            tokens = _tokenize_zh(f"{content} {trigger_tags} {subject}".strip())

            cur = db.execute(
                "INSERT INTO memories("
                "scope_key, source, category, content, tokens, status, pinned, trigger_tags, "
                "tier, importance, subject, recall_count, last_recalled_at, pending_mythos, tier_locked, "
                "created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sk, source, category, content, tokens, status, pinned, trigger_tags,
                    tier, importance, subject, recall_count, last_recalled_at, pending_mythos, tier_locked,
                    created_at, updated_at,
                ),
            )
            new_id = int(cur.lastrowid)
            if status == "active":
                db.execute(
                    "INSERT INTO memories_fts(memory_id, scope_key, tokens) VALUES(?, ?, ?)",
                    (new_id, sk, tokens),
                )
                existing_active_keys.add((sk, content))
            existing_mem_keys.add((sk, content, status))
            mem_imported += 1

        for sd in raw_special_days:
            name = str(sd.get("name") or "").strip()[:60]
            cal = str(sd.get("calendar") or "solar").strip().lower()
            if cal not in ("solar", "lunar"):
                cal = "solar"
            try:
                month = int(sd.get("month") or 0)
                day = int(sd.get("day") or 0)
            except (TypeError, ValueError):
                sd_skipped += 1
                continue
            if not name or not (1 <= month <= 12 and 1 <= day <= 31):
                sd_skipped += 1
                continue
            sd_scope = str(sd.get("scope_key") or "").strip()
            year_val = sd.get("year")
            year_int = int(year_val) if isinstance(year_val, int) and not isinstance(year_val, bool) else None
            cur_sd = db.execute(
                "INSERT OR IGNORE INTO special_days("
                "scope_key, name, calendar, month, day, year, greeting_hint, note, source, enabled, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sd_scope,
                    name,
                    cal,
                    month,
                    day,
                    year_int,
                    str(sd.get("greeting_hint") or "").strip()[:120],
                    str(sd.get("note") or "").strip()[:200],
                    str(sd.get("source") or "manual").strip()[:32] or "manual",
                    1 if sd.get("enabled", True) else 0,
                    float(sd.get("created_at") or now_ts),
                    float(sd.get("updated_at") or now_ts),
                ),
            )
            if cur_sd.rowcount > 0:
                sd_imported += 1
            else:
                sd_skipped += 1

        remapped: dict[tuple[str, int], int] = {}
        if restore_turns and raw_turns:
            # 使用本地自增 ID 重建引用及摘要游标。精确时间和消息 ID 避免同秒同文的两轮被误吞。
            db.execute("CREATE INDEX IF NOT EXISTS idx_turns_restore ON turns(scope_key, created_at)")
            for t in raw_turns:
                sk = t["scope_key"].strip()
                role = t["role"]
                content = t["content"]
                c_at = float(t.get("created_at") or 0)
                msg_id = str(t.get("msg_id") or "")
                sender_id = str(t.get("sender_id") or "")
                exclude = bool(t.get("exclude_recall") or (content and not safe_detail(content)))
                if clean_mode == "merge":
                    existing = db.execute(
                        "SELECT id FROM turns WHERE scope_key=? AND created_at=? AND role=? AND content=? "
                        "AND sender_id=? AND msg_id=? LIMIT 1", (sk, c_at, role, content, sender_id, msg_id)
                    ).fetchone()
                    if existing:
                        if t.get("id"):
                            remapped[(sk, t["id"])] = existing[0]
                        continue
                cur_turn = db.execute(
                    "INSERT INTO turns("
                    "scope_key, role, sender_id, sender_label, msg_id, reply_to_msg_id, "
                    "content, image_note, media_files, sticker, created_at, exclude_recall"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sk,
                        role,
                        str(t.get("sender_id") or ""),
                        str(t.get("sender_label") or ""),
                        str(t.get("msg_id") or ""),
                        str(t.get("reply_to_msg_id") or ""),
                        content,
                        str(t.get("image_note") or ""),
                        str(t.get("media_files") or ""),
                        str(t.get("sticker") or ""),
                        c_at,
                        int(exclude),
                    ),
                )
                if t.get("id"):
                    remapped[(sk, t["id"])] = cur_turn.lastrowid
                if not exclude and not t.get("reply_to_msg_id") and (t.get("media_files") or "") in ("", "[]"):
                    store.index_turn_detail(db, cur_turn.lastrowid, sk, role, content,
                                            str(t.get("image_note") or ""), sender_id)
                if msg_id:
                    db.execute("INSERT OR IGNORE INTO ref_index(scope_key,msg_id,sender_label,content,image_note,created_at) "
                               "VALUES(?,?,?,?,?,?)", (sk, msg_id, str(t.get("sender_label") or role),
                                                       "" if exclude else content,
                                                       "" if exclude else str(t.get("image_note") or ""), c_at))
                turns_imported += 1

        for sm in raw_summaries:
            sk = str(sm.get("scope_key") or "").strip()
            body = str(sm.get("summary") or "").strip()
            if not sk or not body:
                continue
            existing_sm = db.execute("SELECT summary FROM session_summaries WHERE scope_key = ?", (sk,)).fetchone()
            if clean_mode == "merge" and existing_sm and str(existing_sm["summary"] or "").strip():
                continue
            db.execute(
                "INSERT INTO session_summaries("
                "scope_key, summary, last_turn_id, turns_compacted, window_started_at, compacted_at, cooled, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scope_key) DO UPDATE SET "
                "summary=excluded.summary, last_turn_id=excluded.last_turn_id, turns_compacted=excluded.turns_compacted, "
                "window_started_at=excluded.window_started_at, compacted_at=excluded.compacted_at, "
                "cooled=excluded.cooled, updated_at=excluded.updated_at",
                (
                    sk,
                    body,
                    remapped.get((sk, int(sm.get("last_turn_id") or 0)), 0),
                    int(sm.get("turns_compacted") or 0),
                    float(sm.get("window_started_at") or 0.0),
                    float(sm.get("compacted_at") or 0.0),
                    1 if sm.get("cooled") else 0,
                    float(sm.get("updated_at") or now_ts),
                ),
            )
            sum_restored += 1

    return {
        "mode": clean_mode,
        "target_scope": clean_scope or "all",
        "scopes_touched": affected_scopes,
        "memories_imported": mem_imported,
        "memories_skipped": mem_skipped,
        "special_days_imported": sd_imported,
        "special_days_skipped": sd_skipped,
        "summaries_restored": sum_restored,
        "turns_imported": turns_imported,
        "companion_restored": bool(dates),
    }


class MemoryBackupManager:
    """管理服务端紧凑型 Gzip 记忆快照（默认每日自动 1 份，严格按上限滚动清理防占磁盘）。"""

    def __init__(self, backup_dir: Path, *, max_auto_keep: int = 2) -> None:
        self.backup_dir = Path(backup_dir)
        self._files_lock = RLock()
        self.max_auto_keep = max(1, min(7, int(max_auto_keep)))

    def set_max_auto_keep(self, keep: int) -> None:
        self.max_auto_keep = max(1, min(7, int(keep)))
        self.prune_snapshots()

    def _ensure_dir(self) -> None:
        self.backup_dir.mkdir(parents=True, exist_ok=True)

    def safe_path(self, name: str) -> Path:
        clean = Path(str(name or "").strip()).name
        if (clean != name or len(clean) > 160 or not _SAFE_SNAPSHOT_RE.fullmatch(clean)
                or (self.backup_dir / clean).is_symlink()):
            raise ValueError("非法备份文件名")
        return self.backup_dir / clean

    @staticmethod
    def _infer_kind(name: str) -> str:
        if name.startswith("mem_auto_"):
            return "auto"
        if name.startswith("mem_pre_restore_"):
            return "pre_restore"
        return "manual"

    def create_snapshot(
        self,
        store: LiteStore,
        *,
        kind: str = "manual",
        scope_key: str = "",
        include_turns: bool = False,
        tz_name: str = "Asia/Shanghai",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """创建一份 gzip 压缩的结构化记忆快照，并立即按保留上限滚动清理旧备份。"""
        clean_kind = kind if kind in _VALID_KINDS else "manual"
        self._ensure_dir()
        payload = export_memory_bundle(
            store,
            scope_key=scope_key,
            include_inactive=True,
            include_turns=include_turns,
            tz_name=tz_name,
        )
        base_dt = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(_safe_zone(tz_name))
        ts_tag = base_dt.strftime("%Y%m%d_%H%M%S")
        raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw_json) > MAX_BACKUP_BYTES:
            raise ValueError(_SIZE_ERROR)
        with NamedTemporaryFile(dir=self.backup_dir, delete=False) as fh:
            tmp = Path(fh.name)
        try:
            with gzip.open(tmp, "wb", compresslevel=6) as stream:
                stream.write(raw_json)
            if tmp.stat().st_size > MAX_BACKUP_BYTES:
                raise ValueError(_SIZE_ERROR)
            with self._files_lock:
                dst = self.backup_dir / f"mem_{clean_kind}_{ts_tag}.json.gz"
                idx = 1
                while dst.exists() or dst.is_symlink():
                    dst = self.backup_dir / f"mem_{clean_kind}_{ts_tag}_{idx}.json.gz"
                    idx += 1
                tmp.replace(dst)
                result = self._describe_file(dst, payload=payload, tz_name=tz_name)
                self.prune_snapshots()
                return result
        finally:
            tmp.unlink(missing_ok=True)

    def prune_snapshots(self) -> int:
        """严格按类型上限滚动清理最旧快照：自动备份默认只留 1~2 份，绝不挤爆服务器磁盘。"""
        with self._files_lock:
            return self._prune_snapshots()

    def _prune_snapshots(self) -> int:
        if not self.backup_dir.is_dir():
            return 0
        grouped: dict[str, list[Path]] = {"auto": [], "manual": [], "pre_restore": []}
        for p in self.backup_dir.iterdir():
            if p.is_symlink() or not p.is_file() or not _SAFE_SNAPSHOT_RE.fullmatch(p.name):
                continue
            grouped[self._infer_kind(p.name)].append(p)

        limits = {
            "auto": max(1, int(self.max_auto_keep)),
            "manual": _MAX_MANUAL_KEEP,
            "pre_restore": _MAX_PRE_RESTORE_KEEP,
        }
        removed = 0
        for kind, files in grouped.items():
            files.sort(key=lambda f: (f.stat().st_mtime, f.name), reverse=True)
            keep_n = limits[kind]
            for stale in files[keep_n:]:
                try:
                    stale.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed

    def is_daily_auto_backup_due(
        self,
        *,
        tz_name: str = "Asia/Shanghai",
        now_utc: dt.datetime | None = None,
    ) -> bool:
        """检查当天（按用户所在时区）是否尚未生成每日自动备份快照。"""
        today_tag = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(_safe_zone(tz_name)).strftime("%Y%m%d")
        prefix = f"mem_auto_{today_tag}_"
        if not self.backup_dir.is_dir():
            return True
        for p in self.backup_dir.iterdir():
            if not p.is_symlink() and p.is_file() and p.name.startswith(prefix) and _SAFE_SNAPSHOT_RE.fullmatch(p.name):
                return False
        return True

    def _describe_file(
        self,
        path: Path,
        *,
        payload: dict[str, Any] | None = None,
        tz_name: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        st = path.stat()
        meta_counts: dict[str, Any] = {}
        scope_filter = "all"
        exported_at = ""
        include_turns = False
        parsed = payload
        if parsed is None:
            try:
                # 列表只读本程序导出的文件头，避免刷新页面时反复解压多份长历史。
                opener = gzip.open if path.name.endswith(".gz") else open
                with opener(path, "rb") as stream:
                    header = stream.read(4096).decode("utf-8", errors="ignore")
                prefix, sep, _ = header.partition(',"memories":[')
                parsed = json.loads(prefix + "}") if sep else None
            except Exception:
                parsed = None
        if isinstance(parsed, dict):
            meta_counts = parsed.get("counts") if isinstance(parsed.get("counts"), dict) else {}
            scope_filter = str(parsed.get("scope_filter") or "all")
            exported_at = str(parsed.get("exported_at") or "")
            include_turns = bool(parsed.get("include_turns", False))

        return {
            "name": path.name,
            "kind": self._infer_kind(path.name),
            "size_bytes": int(st.st_size),
            "created_at": float(st.st_mtime),
            "mtime": _fmt_ts(st.st_mtime, tz_name),
            "exported_at": exported_at,
            "scope_filter": scope_filter,
            "include_turns": include_turns,
            "counts": meta_counts,
        }

    def list_snapshots(self, *, tz_name: str = "Asia/Shanghai") -> list[dict[str, Any]]:
        with self._files_lock:
            return self._list_snapshots(tz_name=tz_name)

    def _list_snapshots(self, *, tz_name: str) -> list[dict[str, Any]]:
        if not self.backup_dir.is_dir():
            return []
        files = [
            p
            for p in self.backup_dir.iterdir()
            if not p.is_symlink() and p.is_file() and _SAFE_SNAPSHOT_RE.fullmatch(p.name)
        ]
        files.sort(key=lambda f: (f.stat().st_mtime, f.name), reverse=True)
        return [self._describe_file(p, tz_name=tz_name) for p in files]

    def read_snapshot_payload(self, name: str) -> dict[str, Any]:
        p = self.safe_path(name)
        if not p.is_file():
            raise FileNotFoundError(f"快照不存在：{name}")
        if p.stat().st_size > MAX_BACKUP_BYTES:
            raise ValueError(_SIZE_ERROR)
        return parse_backup_bytes(p.read_bytes())

    def delete_snapshot(self, name: str) -> bool:
        with self._files_lock:
            p = self.safe_path(name)
            if not p.is_file():
                return False
            p.unlink()
            return True
