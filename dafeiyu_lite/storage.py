"""轻量 SQLite 存储引擎：短期上下文、FTS5 中文记忆召回、REFIDX 引用索引与 30 秒图文聚合。"""

from __future__ import annotations

import array
import heapq
import json
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

from .context_budget import MAX_INPUT_CHARS, excerpt
from .embedding_client import content_sha1, cosine_dot, pack_vector, unpack_vector
from .memory_cues import clean_tags, has_new_detail, meaningful_terms, memory_document, safe_detail, scene_terms, strong_match
from .memory_graph import expand_graph_ppr, extract_entity_nodes, extract_query_entities
from .qq_media import MAX_IMAGES
from .special_days import SpecialDayRecord, extract_special_days_from_text


@dataclass(slots=True)
class TurnRecord:
    """单轮对话记录。"""

    role: str
    sender_id: str
    sender_label: str
    msg_id: str
    reply_to_msg_id: str
    content: str
    image_note: str
    sticker: str
    created_at: float
    id: int = 0
    media_files: tuple[str, ...] = ()
    exclude_recall: bool = False


def _parse_media_files(raw: str | None) -> tuple[str, ...]:
    """解析 turns.media_files JSON 数组并过滤非法路径片段。"""
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return ()
    if not isinstance(parsed, list):
        return ()
    clean: list[str] = []
    for item in parsed:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or "/" in name or "\\" in name or Path(name).name != name:
            continue
        clean.append(name)
    return tuple(clean)


TIER_MYTHOS = 1
TIER_OPUS = 2
TIER_SONNET = 3

TIER_NAMES: dict[int, str] = {
    TIER_MYTHOS: "mythos",
    TIER_OPUS: "opus",
    TIER_SONNET: "sonnet",
}
MAX_MYTHOS_PER_SCOPE = 12


def normalize_tier(raw: object, *, default: int = TIER_OPUS) -> int:
    """将层级名称或数字归一化为 1(Mythos) / 2(Opus) / 3(Sonnet)。"""
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, int):
        return raw if raw in (TIER_MYTHOS, TIER_OPUS, TIER_SONNET) else default
    s = str(raw).strip().lower()
    if s in ("1", "mythos", "core", "pinned", "t1"):
        return TIER_MYTHOS
    if s in ("2", "opus", "long", "normal", "t2"):
        return TIER_OPUS
    if s in ("3", "sonnet", "detail", "daily", "t3"):
        return TIER_SONNET
    return default


def default_importance_for_tier(tier: int) -> int:
    if tier == TIER_MYTHOS:
        return 9
    if tier == TIER_SONNET:
        return 2
    return 5


@dataclass(slots=True)
class MemoryRecord:
    """持久化记忆条目（三级金字塔：Mythos / Opus / Sonnet）。"""

    id: int
    scope_key: str
    source: str
    category: str
    content: str
    status: str
    supersedes_id: int | None
    created_at: float
    updated_at: float
    pinned: bool = False
    trigger_tags: str = ""
    tier: int = TIER_OPUS
    importance: int = 5
    subject: str = ""
    recall_count: int = 0
    last_recalled_at: float = 0.0
    pending_mythos: bool = False
    tier_locked: bool = False
    expires_at: float = 0.0

    @property
    def tier_name(self) -> str:
        return TIER_NAMES.get(self.tier, "opus")


@dataclass(slots=True)
class RefEntry:
    """消息引用缓存条目。"""

    scope_key: str
    msg_id: str
    sender_label: str
    content: str
    image_note: str
    created_at: float


@dataclass(slots=True)
class StickerRecord:
    """表情包库条目。"""

    id: int
    legacy_id: int | None
    alias: str
    file_name: str
    fmt: str
    is_exclusive: bool
    tags: str
    scene: str
    description: str
    enabled: bool
    usage_count: int
    last_used_at: float
    created_at: float


@dataclass(slots=True)
class EpisodeRecord:
    """历史情景对话切片（L3 向量回忆单元）。"""

    id: int
    scope_key: str
    start_turn_id: int
    end_turn_id: int
    started_at: float
    ended_at: float
    turn_count: int
    content: str
    score: float = 0.0


@dataclass(slots=True)
class SessionSummaryRecord:
    """单作用域长寿命窗口的滚动压缩前情提要。"""

    scope_key: str
    summary: str
    last_turn_id: int
    turns_compacted: int
    window_started_at: float
    compacted_at: float
    cooled: bool
    updated_at: float


@dataclass(slots=True)
class ConsolidationLogRecord:
    """记忆定期整理归纳留痕记录（支持一键撤销恢复）。"""

    id: int
    scope_key: str
    action: str  # "merge" | "archive"
    source_ids: tuple[int, ...]
    new_memory_id: int | None
    reason: str
    reverted: bool
    created_at: float


@dataclass(slots=True)
class PendingMediaEntry:
    """同群同人 30 秒窗口内的挂起图片/文本请求。"""

    kind: str  # "images" | "question"
    urls: tuple[str, ...]
    text: str
    created_at: float


def _tokenize_zh(text: str) -> str:
    """为中文和英文混合文本生成适合 unicode61 FTS5 的 2-gram + 词元串。"""
    cleaned = text.strip()
    if not cleaned:
        return ""
    tokens: list[str] = []
    # 提取连续英文/数字词元
    for word in re.findall(r"[A-Za-z0-9_.-]+", cleaned):
        tokens.append(word.lower())
    # 对汉字片段生成 2-gram 与单字词元，提升中文短语召回率
    for seq in re.findall(r"[\u4e00-\u9fff]+", cleaned):
        if len(seq) == 1:
            tokens.append(seq)
        else:
            for i in range(len(seq) - 1):
                tokens.append(seq[i : i + 2])
    # 去重保序
    return " ".join(dict.fromkeys(tokens))


def _extract_query_terms(query_text: str) -> list[str]:
    """从用户输入提取检索词元（英文词 + 中文 2-gram）。"""
    terms: list[str] = []
    for word in re.findall(r"[A-Za-z0-9_.-]+", query_text):
        if len(word) >= 2 or word.isdigit():
            terms.append(word.lower())
    for seq in re.findall(r"[\u4e00-\u9fff]+", query_text):
        if len(seq) == 1:
            terms.append(seq)
        else:
            for i in range(len(seq) - 1):
                terms.append(seq[i : i + 2])
    return list(dict.fromkeys(terms))


def detail_query(text: str) -> str:
    """先剔除代词与常用寒暄，避免一句「今天怎么样」召回所有含「今天」的记录。"""
    tokens = _extract_query_terms(text)
    scenes = _extract_query_terms(scene_terms(text))
    useful = meaningful_terms(tokens + scenes)
    terms = [t for t in tokens if t in useful]
    # FTS5 每次最多查询 24 个词。先讲一天的经历再提问时，也要留位置给句尾和场景词。
    ordered = [*scenes[:10], *terms[-10:], *terms, *scenes]
    return " ".join(dict.fromkeys(t for t in ordered if t in useful))


class LiteStore:
    """负责单库隔离存储与 30 秒同群同人图文聚合。"""

    def __init__(self, db_path: Path, *, media_window_sec: int = 30) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_window_sec = media_window_sec
        self._pending_media: dict[tuple[str, str], PendingMediaEntry] = {}
        self._thread_local = threading.local()
        self._conn_lock = threading.Lock()
        self._active_conns: dict[int, set[sqlite3.Connection]] = {}
        self._init_schema()
        self.backfill_turn_details()
        self.backfill_memory_graph()

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        if readonly:
            conn.execute("PRAGMA query_only=ON;")
        return conn

    def _register_conn(self, conn: sqlite3.Connection) -> int:
        tid = threading.get_ident()
        with self._conn_lock:
            self._active_conns.setdefault(tid, set()).add(conn)
        return tid

    def _unregister_conn(self, tid: int, conn: sqlite3.Connection) -> None:
        with self._conn_lock:
            bucket = self._active_conns.get(tid)
            if bucket is not None:
                bucket.discard(conn)
                if not bucket:
                    self._active_conns.pop(tid, None)

    @contextmanager
    def thread_session(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        """在当前工作线程内复用一条隔离的 SQLite 连接，并在退出时确定性关闭，避免反复建连与遗留锁。"""
        depth = int(getattr(self._thread_local, "depth", 0))
        existing = getattr(self._thread_local, "conn", None)
        if depth > 0 and existing is not None:
            self._thread_local.depth = depth + 1
            try:
                yield existing
            finally:
                self._thread_local.depth = depth
            return
        conn = self._connect(readonly=readonly)
        tid = self._register_conn(conn)
        self._thread_local.conn = conn
        self._thread_local.depth = 1
        try:
            yield conn
        finally:
            self._thread_local.depth = 0
            self._thread_local.conn = None
            self._unregister_conn(tid, conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def _connection(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        """在工作线程会话内复用隔离连接；普通同步调用则按需打开并在退出时立即关闭。"""
        existing = getattr(self._thread_local, "conn", None)
        if existing is not None and int(getattr(self._thread_local, "depth", 0)) > 0:
            yield existing
            return
        conn = self._connect(readonly=readonly)
        tid = self._register_conn(conn)
        try:
            yield conn
        finally:
            self._unregister_conn(tid, conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def interrupt_thread(self, thread_id: int | None) -> int:
        """线程安全地中断指定工作线程上正在执行的 SQLite 查询（用于超时/取消止损）。"""
        if thread_id is None:
            return 0
        with self._conn_lock:
            conns = tuple(self._active_conns.get(int(thread_id), ()))
        interrupted = 0
        for conn in conns:
            try:
                conn.interrupt()
                interrupted += 1
            except sqlite3.Error:
                pass
        return interrupted

    def interrupt_all_connections(self) -> int:
        """线程安全地中断所有活跃登记连接上的在途 SQLite 查询（用于关闭清理）。"""
        with self._conn_lock:
            conns = [c for bucket in self._active_conns.values() for c in bucket]
        interrupted = 0
        for conn in conns:
            try:
                conn.interrupt()
                interrupted += 1
            except sqlite3.Error:
                pass
        return interrupted

    def close(self) -> None:
        """确定性中断并清理已登记的线程连接（在线程池关闭后调用，确保测试清理无残留文件锁）。"""
        self.interrupt_all_connections()
        existing = getattr(self._thread_local, "conn", None)
        if existing is not None:
            self._thread_local.depth = 0
            self._thread_local.conn = None
            try:
                existing.close()
            except sqlite3.Error:
                pass
        with self._conn_lock:
            self._active_conns.clear()

    def _init_schema(self) -> None:
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL;")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS binding (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    group_id TEXT NOT NULL,
                    sender TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    role TEXT NOT NULL,
                    sender_id TEXT NOT NULL DEFAULT '',
                    sender_label TEXT NOT NULL DEFAULT '',
                    msg_id TEXT NOT NULL DEFAULT '',
                    reply_to_msg_id TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    image_note TEXT NOT NULL DEFAULT '',
                    media_files TEXT NOT NULL DEFAULT '',
                    exclude_recall INTEGER NOT NULL DEFAULT 0,
                    sticker TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_turns_scope_id ON turns(scope_key, id DESC);

                CREATE TABLE IF NOT EXISTS notebook_options (
                    scope_key TEXT PRIMARY KEY,
                    revision TEXT NOT NULL,
                    words_enabled INTEGER NOT NULL DEFAULT 1,
                    diary_enabled INTEGER NOT NULL DEFAULT 1,
                    auto_learn_enabled INTEGER NOT NULL DEFAULT 1,
                    memory_extracted_at REAL NOT NULL DEFAULT 0,
                    memory_extracted_count INTEGER NOT NULL DEFAULT 0,
                    last_auto_learn_turn_id INTEGER NOT NULL DEFAULT 0,
                    last_auto_learn_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS notebook_words (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    norm TEXT NOT NULL,
                    term TEXT NOT NULL,
                    meaning TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'manual',
                    UNIQUE (scope_key,kind,norm)
                );
                CREATE TABLE IF NOT EXISTS notebook_word_dismissed (
                    scope_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    norm TEXT NOT NULL,
                    dismissed_at REAL NOT NULL,
                    PRIMARY KEY (scope_key, kind, norm)
                );
                CREATE TABLE IF NOT EXISTS notebook_diary (
                    turn_id INTEGER PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
                    scope_key TEXT NOT NULL,
                    day TEXT NOT NULL,
                    hm TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_diary_scope_day ON notebook_diary(scope_key,day,turn_id DESC);

                CREATE TABLE IF NOT EXISTS notebook_diary_stories (
                    scope_key TEXT NOT NULL,
                    day TEXT NOT NULL,
                    title TEXT NOT NULL,
                    story TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    source_turn_count INTEGER NOT NULL DEFAULT 0,
                    source_timeline_count INTEGER NOT NULL DEFAULT 0,
                    model_used TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'llm',
                    PRIMARY KEY (scope_key, day)
                );
                CREATE INDEX IF NOT EXISTS idx_diary_stories_scope_day ON notebook_diary_stories(scope_key, day DESC);

                CREATE TABLE IF NOT EXISTS reminder_options (
                    scope_key TEXT PRIMARY KEY,
                    revision TEXT NOT NULL,
                    push_enabled INTEGER NOT NULL DEFAULT 0,
                    care_enabled INTEGER NOT NULL DEFAULT 0,
                    last_care_day TEXT NOT NULL DEFAULT '',
                    last_push_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS reminder_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    due_at REAL NOT NULL,
                    anchor_at REAL NOT NULL,
                    timezone TEXT NOT NULL,
                    repeat TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    push_attempted INTEGER NOT NULL DEFAULT 0,
                    claim TEXT NOT NULL DEFAULT '',
                    lease_until REAL NOT NULL DEFAULT 0,
                    delivered_at REAL NOT NULL DEFAULT 0,
                    delivered_via TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reminder_due ON reminder_tasks(scope_key,state,due_at);

                CREATE VIRTUAL TABLE IF NOT EXISTS turn_details_fts USING fts5(tokens, tokenize='unicode61');
                CREATE TRIGGER IF NOT EXISTS delete_turn_detail AFTER DELETE ON turns WHEN OLD.role='user'
                BEGIN
                    DELETE FROM turn_details_fts WHERE rowid=OLD.id;
                END;

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    tokens TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    supersedes_id INTEGER REFERENCES memories(id),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope_status ON memories(scope_key, status, id DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_scope_active_content
                    ON memories(scope_key, content) WHERE status = 'active';

                CREATE TABLE IF NOT EXISTS memory_reconcile_queue (
                    memory_id INTEGER PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    retry_at REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TRIGGER IF NOT EXISTS cancel_inactive_reconcile AFTER UPDATE OF status ON memories
                WHEN NEW.status != 'active'
                BEGIN
                    DELETE FROM memory_reconcile_queue WHERE memory_id = NEW.id;
                END;

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    scope_key UNINDEXED,
                    tokens,
                    tokenize = 'unicode61'
                );

                CREATE TABLE IF NOT EXISTS ref_index (
                    scope_key TEXT NOT NULL,
                    msg_id TEXT NOT NULL,
                    sender_label TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    image_note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    turn_id INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (scope_key, msg_id)
                );

                CREATE TABLE IF NOT EXISTS stickers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    legacy_id INTEGER,
                    alias TEXT NOT NULL UNIQUE,
                    file_name TEXT NOT NULL,
                    fmt TEXT NOT NULL,
                    is_exclusive INTEGER NOT NULL DEFAULT 1,
                    tags TEXT NOT NULL DEFAULT '',
                    scene TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    tokens TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    usage_count INTEGER NOT NULL DEFAULT 0,
                    last_used_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_stickers_enabled_usage
                    ON stickers(enabled, is_exclusive DESC, usage_count DESC, id ASC);

                CREATE VIRTUAL TABLE IF NOT EXISTS stickers_fts USING fts5(
                    sticker_id UNINDEXED,
                    tokens,
                    tokenize = 'unicode61'
                );

                CREATE TABLE IF NOT EXISTS memory_vectors (
                    memory_id INTEGER PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    model TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    vec BLOB NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memory_graph_edges (
                    memory_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                    scope_key TEXT NOT NULL,
                    entity TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 0.65,
                    PRIMARY KEY (memory_id, entity)
                );
                CREATE INDEX IF NOT EXISTS idx_memory_graph_scope_entity
                    ON memory_graph_edges(scope_key, entity);

                CREATE TABLE IF NOT EXISTS turn_episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    start_turn_id INTEGER NOT NULL,
                    end_turn_id INTEGER NOT NULL,
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL,
                    turn_count INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    dim INTEGER NOT NULL DEFAULT 0,
                    vec BLOB,
                    updated_at REAL NOT NULL,
                    UNIQUE(scope_key, start_turn_id, end_turn_id)
                );
                CREATE INDEX IF NOT EXISTS idx_turn_episodes_scope
                    ON turn_episodes(scope_key, end_turn_id DESC);

                CREATE TABLE IF NOT EXISTS sticker_vectors (
                    sticker_id INTEGER PRIMARY KEY REFERENCES stickers(id) ON DELETE CASCADE,
                    model TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    has_image INTEGER NOT NULL DEFAULT 0,
                    vec BLOB NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_summaries (
                    scope_key TEXT PRIMARY KEY,
                    summary TEXT NOT NULL DEFAULT '',
                    last_turn_id INTEGER NOT NULL DEFAULT 0,
                    turns_compacted INTEGER NOT NULL DEFAULT 0,
                    window_started_at REAL NOT NULL DEFAULT 0,
                    compacted_at REAL NOT NULL DEFAULT 0,
                    cooled INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS consolidation_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    action TEXT NOT NULL,
                    source_ids_json TEXT NOT NULL,
                    new_memory_id INTEGER,
                    reason TEXT NOT NULL DEFAULT '',
                    reverted INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_consolidation_logs_scope
                    ON consolidation_logs(scope_key, id DESC);

                CREATE TABLE IF NOT EXISTS special_days (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL,
                    calendar TEXT NOT NULL DEFAULT 'solar',
                    month INTEGER NOT NULL,
                    day INTEGER NOT NULL,
                    year INTEGER,
                    greeting_hint TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_special_days_unique
                    ON special_days(scope_key, calendar, month, day, name);

                CREATE TABLE IF NOT EXISTS watch_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plugin_id TEXT NOT NULL,
                    task_type TEXT NOT NULL DEFAULT 'generic',
                    target_key TEXT NOT NULL,
                    target_label TEXT NOT NULL,
                    params_json TEXT NOT NULL DEFAULT '{}',
                    cursor_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'active',
                    poll_interval_sec INTEGER NOT NULL DEFAULT 600,
                    last_checked_at REAL NOT NULL DEFAULT 0,
                    last_event_at REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_watch_tasks_unique
                    ON watch_tasks(plugin_id, task_type, target_key);
                CREATE INDEX IF NOT EXISTS idx_watch_tasks_status
                    ON watch_tasks(status, plugin_id);

                CREATE TABLE IF NOT EXISTS watch_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    plugin_id TEXT NOT NULL,
                    event_uid TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    raw_text TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    delivered_via TEXT NOT NULL DEFAULT '',
                    delivered_at REAL NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_watch_events_uid
                    ON watch_events(plugin_id, event_uid);
                CREATE INDEX IF NOT EXISTS idx_watch_events_unread
                    ON watch_events(delivered_via, created_at DESC);
                """
            )
            cols = {row["name"] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
            if "pinned" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            if "trigger_tags" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN trigger_tags TEXT NOT NULL DEFAULT ''")
            if "tier" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN tier INTEGER NOT NULL DEFAULT 2")
            if "importance" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN importance INTEGER NOT NULL DEFAULT 5")
            if "subject" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN subject TEXT NOT NULL DEFAULT ''")
            if "recall_count" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN recall_count INTEGER NOT NULL DEFAULT 0")
            if "last_recalled_at" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN last_recalled_at REAL NOT NULL DEFAULT 0")
            if "pending_mythos" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN pending_mythos INTEGER NOT NULL DEFAULT 0")
            if "tier_locked" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN tier_locked INTEGER NOT NULL DEFAULT 0")
            if "expires_at" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN expires_at REAL NOT NULL DEFAULT 0")
            db.execute("UPDATE memories SET tier = 1, importance = MAX(importance, 9) WHERE pinned = 1 AND tier != 1")
            db.execute("UPDATE memories SET pinned = 1 WHERE tier = 1 AND pinned = 0")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_pinned "
                "ON memories(scope_key, status, pinned DESC, updated_at DESC, id DESC)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_tier "
                "ON memories(scope_key, status, tier ASC, importance DESC, updated_at DESC, id DESC)"
            )
            if not any(row["name"] == "turn_id" for row in db.execute("PRAGMA table_info(ref_index)")):
                db.execute("ALTER TABLE ref_index ADD COLUMN turn_id INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE INDEX IF NOT EXISTS idx_refs_turn ON ref_index(turn_id) WHERE turn_id > 0")
            turn_cols = {row["name"] for row in db.execute("PRAGMA table_info(turns)").fetchall()}
            if "media_files" not in turn_cols:
                db.execute("ALTER TABLE turns ADD COLUMN media_files TEXT NOT NULL DEFAULT ''")
            if "exclude_recall" not in turn_cols:
                db.execute("ALTER TABLE turns ADD COLUMN exclude_recall INTEGER NOT NULL DEFAULT 0")
            nb_opt_cols = {row["name"] for row in db.execute("PRAGMA table_info(notebook_options)").fetchall()}
            if "auto_learn_enabled" not in nb_opt_cols:
                db.execute("ALTER TABLE notebook_options ADD COLUMN auto_learn_enabled INTEGER NOT NULL DEFAULT 1")
            if "memory_extracted_at" not in nb_opt_cols:
                db.execute("ALTER TABLE notebook_options ADD COLUMN memory_extracted_at REAL NOT NULL DEFAULT 0")
            if "memory_extracted_count" not in nb_opt_cols:
                db.execute("ALTER TABLE notebook_options ADD COLUMN memory_extracted_count INTEGER NOT NULL DEFAULT 0")
            if "last_auto_learn_turn_id" not in nb_opt_cols:
                db.execute("ALTER TABLE notebook_options ADD COLUMN last_auto_learn_turn_id INTEGER NOT NULL DEFAULT 0")
            if "last_auto_learn_at" not in nb_opt_cols:
                db.execute("ALTER TABLE notebook_options ADD COLUMN last_auto_learn_at REAL NOT NULL DEFAULT 0")
            # 旧开关仅用于兼容。恢复收录时从现在起学习，不追溯关闭期间的聊天。
            db.execute(
                """UPDATE notebook_options SET
                   last_auto_learn_turn_id=CASE WHEN auto_learn_enabled=0 OR words_enabled=0 THEN
                     MAX(last_auto_learn_turn_id, COALESCE((SELECT MAX(id) FROM turns
                          WHERE turns.scope_key=notebook_options.scope_key),0))
                     ELSE last_auto_learn_turn_id END,
                   auto_learn_enabled=1,diary_enabled=1
                   WHERE auto_learn_enabled=0 OR diary_enabled=0"""
            )
            nb_word_cols = {row["name"] for row in db.execute("PRAGMA table_info(notebook_words)").fetchall()}
            if "source" not in nb_word_cols:
                db.execute("ALTER TABLE notebook_words ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
            db.execute(
                """CREATE TABLE IF NOT EXISTS notebook_diary_stories (
                       scope_key TEXT NOT NULL,
                       day TEXT NOT NULL,
                       title TEXT NOT NULL,
                       story TEXT NOT NULL,
                       updated_at REAL NOT NULL,
                       source_turn_count INTEGER NOT NULL DEFAULT 0,
                       source_timeline_count INTEGER NOT NULL DEFAULT 0,
                       model_used TEXT NOT NULL DEFAULT '',
                       mode TEXT NOT NULL DEFAULT 'llm',
                       PRIMARY KEY (scope_key, day)
                   )"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_diary_stories_scope_day ON notebook_diary_stories(scope_key, day DESC)"
            )

    # ---------- 绑定与简单键值状态 ----------

    def get_group_target(self) -> tuple[str, str] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT group_id, sender FROM binding WHERE slot = 1").fetchone()
            return (row["group_id"], row["sender"]) if row else None

    def set_group_target(self, group_id: str, sender: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO binding VALUES (1, ?, ?)", (group_id, sender))

    def get_kv(self, key: str) -> str | None:
        with self._connection(readonly=True) as db:
            row = db.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO kv_state (key, value) VALUES (?, ?)", (key, value))

    # ---------- 短期上下文轮次 ----------

    @staticmethod
    def index_turn_detail(db: sqlite3.Connection, turn_id: int, scope_key: str, role: str,
                          content: str, image_note: str, sender_id: str) -> None:
        # 只有本人私聊的文字可进入本地细节索引；原文仍只有 turns 一份。
        if (role != "user" or not scope_key.startswith("private:") or image_note
                or not sender_id or sender_id == "webui_owner" or scope_key != f"private:{sender_id}"
                or not 3 <= len(content) <= MAX_INPUT_CHARS or not safe_detail(content)):
            return
        tokens = _tokenize_zh(content)
        if tokens:
            db.execute("INSERT OR REPLACE INTO turn_details_fts(rowid,tokens) VALUES (?,?)", (turn_id, tokens))

    def backfill_turn_details(self, batch: int = 500) -> int:
        """旧库从最近的记录开始分批回填，重启后接着上次的游标走。"""
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT value FROM kv_state WHERE key='detail_backfill_before'").fetchone()
            if row and row[0] == "0":
                return 0
            before = int(row[0]) if row else 2**63 - 1
            rows = db.execute(
                "SELECT id,scope_key,role,content,image_note,sender_id FROM turns "
                "WHERE id < ? AND role='user' AND scope_key LIKE 'private:%' AND length(content) <= ? "
                "AND media_files IN ('','[]') AND reply_to_msg_id='' AND exclude_recall=0 "
                "ORDER BY id DESC LIMIT ?", (before, MAX_INPUT_CHARS, batch)
            ).fetchall()
            for r in rows:
                self.index_turn_detail(db, *r)
            cursor = rows[-1]["id"] if len(rows) == batch else 0
            db.execute("INSERT OR REPLACE INTO kv_state VALUES('detail_backfill_before',?)", (str(cursor),))
            return len(rows)

    def search_turn_details(self, scope_key: str, query: str, *, before_id: int | None,
                            limit: int = 2) -> list[EpisodeRecord]:
        """向量缺失时找用户亲口说过的往事。负 ID 和情景向量的正 ID 分开。"""
        if not before_id or not scope_key.startswith("private:") or limit <= 0:
            return []
        cues = detail_query(query).split()
        terms = set(cues)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in cues[:32])
        with self._connection(readonly=True) as db:
            # 固定 FTS 在外层，避免 SQLite 先遍历整段会话，再对每个历史 ID 重跑全文查询。
            rows = db.execute(
                """SELECT t.id,t.content,t.created_at,f.tokens FROM turn_details_fts f
                   CROSS JOIN turns t ON t.id=f.rowid WHERE turn_details_fts MATCH ? AND t.scope_key=?
                   AND t.role='user' AND t.scope_key='private:' || t.sender_id AND t.reply_to_msg_id='' AND t.exclude_recall=0
                   AND t.image_note='' AND t.media_files IN ('','[]') AND t.id < ? ORDER BY bm25(turn_details_fts),t.id DESC LIMIT 16""",
                (match, scope_key, before_id),
            ).fetchall()
        hits = []
        seen = set()
        for r in rows:
            body = r["content"].strip()
            if (body in seen or not safe_detail(body) or body.endswith(("?", "？"))
                    or not strong_match(query, terms, set(r["tokens"].split()))):
                continue
            seen.add(body)
            hits.append(EpisodeRecord(-r["id"], scope_key, r["id"], r["id"], r["created_at"],
                                      r["created_at"], 1, "主人当时说：" + excerpt(body, terms, 300), 0.0))
            if len(hits) == limit:
                break
        return hits

    def append_turn(
        self,
        scope_key: str,
        *,
        role: str,
        content: str,
        sender_id: str = "",
        sender_label: str = "",
        msg_id: str = "",
        reply_to_msg_id: str = "",
        image_note: str = "",
        media_files: Sequence[str] = (),
        exclude_recall: bool = False,
        sticker: str = "",
        created_at: float | None = None,
        message_refs: Sequence[tuple[str, str, str]] = (),
        diary_stamp: tuple[str, str] | None = None,
    ) -> None:
        ts = time.time() if created_at is None else float(created_at)
        clean_media = [
            name
            for raw in media_files
            if (name := str(raw or "").strip()) and "/" not in name and "\\" not in name and Path(name).name == name
        ]
        media_json = json.dumps(clean_media, ensure_ascii=False) if clean_media else ""
        # 不改动用户可见的历史记录，单独标明禁止进入长期召回的消息。
        exclude_recall = bool(exclude_recall or (content and not safe_detail(content)))
        with closing(self._connect()) as db, db:
            inserted = db.execute(
                """
                INSERT INTO turns (
                    scope_key, role, sender_id, sender_label, msg_id,
                    reply_to_msg_id, content, image_note, media_files, sticker, created_at, exclude_recall
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope_key,
                    role,
                    sender_id,
                    sender_label,
                    msg_id,
                    reply_to_msg_id,
                    content,
                    image_note,
                    media_json,
                    sticker,
                    ts,
                    int(exclude_recall),
                ),
            )
            if not exclude_recall and not clean_media and not reply_to_msg_id:
                self.index_turn_detail(db, inserted.lastrowid, scope_key, role, content, image_note, sender_id)
                if (diary_stamp and role == "user" and sender_id and scope_key == f"private:{sender_id}"
                        and not image_note):
                    # 调用方仅为已绑定主人的合规发言生成时间戳，无需先访问手账创建设置。
                    db.execute(
                        "INSERT INTO notebook_diary(turn_id,scope_key,day,hm) VALUES(?,?,?,?)",
                        (inserted.lastrowid, scope_key, *diary_stamp),
                    )
            # 连发按一轮记忆，但 QQ 可逐句引用。原始 id 和 REFIDX 必须共用同一条隐私规则。
            refs = message_refs or ([(msg_id, content, image_note)] if msg_id else [])
            if refs:
                db.executemany(
                    """INSERT OR IGNORE INTO ref_index
                       (scope_key, msg_id, sender_label, content, image_note, created_at, turn_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    [(scope_key, key, sender_label or role, "" if exclude_recall else body,
                      "" if exclude_recall else note, ts, inserted.lastrowid) for key, body, note in refs if key],
                )

    def recent_turns(self, scope_key: str, limit: int = 12, *, through_id: int | None = None) -> list[TurnRecord]:
        with self._connection(readonly=True) as db:
            rows = db.execute(
                """
                SELECT id, role, sender_id, sender_label, msg_id, reply_to_msg_id,
                       content, image_note, media_files, sticker, created_at, exclude_recall
                FROM turns
                WHERE scope_key = ? AND id <= ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, through_id if through_id is not None else 2**63 - 1, limit),
            ).fetchall()
        return [
            TurnRecord(
                role=r["role"],
                sender_id=r["sender_id"],
                sender_label=r["sender_label"],
                msg_id=r["msg_id"],
                reply_to_msg_id=r["reply_to_msg_id"],
                content=r["content"],
                image_note=r["image_note"],
                sticker=r["sticker"],
                created_at=r["created_at"],
                id=int(r["id"]),
                media_files=_parse_media_files(r["media_files"]),
                exclude_recall=bool(r["exclude_recall"]),
            )
            for r in reversed(rows)
        ]

    def count_turns(self, scope_key: str) -> int:
        """返回指定作用域的历史对话总条数。"""
        with closing(self._connect()) as db:
            row = db.execute("SELECT COUNT(*) AS cnt FROM turns WHERE scope_key = ?", (scope_key,)).fetchone()
            return int(row["cnt"] or 0) if row else 0

    def count_assistant_turns_since(self, scope_key: str, since_ts: float) -> int:
        """统计某作用域在指定时间戳之后助手回复的次数（用于当天节日祝福自然控频）。"""
        with self._connection(readonly=True) as db:
            row = db.execute(
                "SELECT COUNT(*) AS cnt FROM turns WHERE scope_key = ? AND role = 'assistant' AND created_at >= ?",
                (scope_key, float(since_ts)),
            ).fetchone()
            return int(row["cnt"] or 0) if row else 0

    # ---------- 自定义与自主学习的特殊日子（生日 / 纪念日 / 专属节日） ----------

    def upsert_special_day(
        self,
        *,
        name: str,
        calendar: str,
        month: int,
        day: int,
        scope_key: str = "",
        year: int | None = None,
        greeting_hint: str = "",
        note: str = "",
        source: str = "manual",
        enabled: bool = True,
    ) -> int | None:
        """幂等新增或更新一条特殊日子记录；自主学习绝不覆盖用户手动配置。"""
        clean_name = (name or "").strip()[:40]
        cal = "lunar" if (calendar or "").strip().lower() == "lunar" else "solar"
        clean_scope = (scope_key or "").strip()
        m = int(month)
        d = int(day)
        if not clean_name or not (1 <= m <= 12) or not (1 <= d <= (30 if cal == "lunar" else 31)):
            raise ValueError("特殊日子名称不能为空且月份/日期需合法")
        y = int(year) if year is not None else None
        if y is not None and not (1900 <= y <= 2100):
            y = None
        src = source if source in ("manual", "learned", "builtin") else "manual"
        ts = time.time()
        with closing(self._connect()) as db, db:
            existing = db.execute(
                """
                SELECT id, source FROM special_days
                WHERE scope_key = ? AND calendar = ? AND month = ? AND day = ? AND name = ?
                """,
                (clean_scope, cal, m, d, clean_name),
            ).fetchone()
            if existing:
                if existing["source"] == "manual" and src == "learned":
                    return int(existing["id"])
                db.execute(
                    """
                    UPDATE special_days
                    SET year = COALESCE(?, year),
                        greeting_hint = CASE WHEN ? != '' THEN ? ELSE greeting_hint END,
                        note = CASE WHEN ? != '' THEN ? ELSE note END,
                        source = ?,
                        enabled = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (y, greeting_hint.strip()[:120], greeting_hint.strip()[:120], note.strip()[:200], note.strip()[:200], src, int(enabled), ts, int(existing["id"])),
                )
                return int(existing["id"])
            cur = db.execute(
                """
                INSERT INTO special_days (
                    scope_key, name, calendar, month, day, year,
                    greeting_hint, note, source, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_scope,
                    clean_name,
                    cal,
                    m,
                    d,
                    y,
                    greeting_hint.strip()[:120],
                    note.strip()[:200],
                    src,
                    int(enabled),
                    ts,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def list_special_days(
        self,
        *,
        scope_key: str | None = None,
        include_disabled: bool = True,
    ) -> list[SpecialDayRecord]:
        """列出特殊日子记录（scope_key=None 返回全部，指定 scope_key 返回全局+该作用域）。"""
        with self._connection(readonly=True) as db:
            conds: list[str] = []
            params: list[object] = []
            if scope_key is not None:
                conds.append("(scope_key = '' OR scope_key = ?)")
                params.append(scope_key)
            if not include_disabled:
                conds.append("enabled = 1")
            where_sql = f"WHERE {' AND '.join(conds)}" if conds else ""
            rows = db.execute(
                f"SELECT * FROM special_days {where_sql} ORDER BY calendar ASC, month ASC, day ASC, id ASC",
                params,
            ).fetchall()
        return [
            SpecialDayRecord(
                id=int(r["id"]),
                scope_key=str(r["scope_key"] or ""),
                name=str(r["name"]),
                calendar=str(r["calendar"]),
                month=int(r["month"]),
                day=int(r["day"]),
                year=int(r["year"]) if r["year"] is not None else None,
                greeting_hint=str(r["greeting_hint"] or ""),
                note=str(r["note"] or ""),
                source=str(r["source"] or "manual"),
                enabled=bool(r["enabled"]),
                created_at=float(r["created_at"] or 0.0),
                updated_at=float(r["updated_at"] or 0.0),
            )
            for r in rows
        ]

    def delete_special_day(self, sd_id: int) -> bool:
        """删除一条自定义或自主学习的特殊日子记录。"""
        with closing(self._connect()) as db, db:
            cur = db.execute("DELETE FROM special_days WHERE id = ?", (int(sd_id),))
            return bool(cur.rowcount)

    def sync_special_days_from_memories(self, scope_key: str = "") -> int:
        """扫描活跃长期记忆中的生日/纪念日并自动幂等写入 special_days（source='learned'）。"""
        with closing(self._connect()) as db:
            if scope_key:
                rows = db.execute(
                    "SELECT scope_key, content FROM memories WHERE status = 'active' AND scope_key = ?",
                    (scope_key,),
                ).fetchall()
            else:
                rows = db.execute("SELECT scope_key, content FROM memories WHERE status = 'active'").fetchall()
        before = {(s.scope_key, s.calendar, s.month, s.day, s.name) for s in self.list_special_days()}
        added = 0
        for r in rows:
            sk = str(r["scope_key"] or "")
            for item in extract_special_days_from_text(str(r["content"] or "")):
                sig = (sk, item["calendar"], item["month"], item["day"], item["name"])
                try:
                    self.upsert_special_day(
                        scope_key=sk,
                        name=item["name"],
                        calendar=item["calendar"],
                        month=item["month"],
                        day=item["day"],
                        year=item["year"],
                        greeting_hint=item["greeting_hint"],
                        note=item["note"],
                        source="learned",
                    )
                    if sig not in before:
                        before.add(sig)
                        added += 1
                except ValueError:
                    continue
        return added

    def query_turns_history(
        self,
        scope_key: str,
        *,
        q: str = "",
        media: str = "all",
        before_id: int | None = None,
        limit: int = 50,
    ) -> dict:
        """按作用域、关键词、图片/表情包筛选并游标分页查询全量历史对话（不输入模型上下文）。"""
        safe_limit = max(1, min(100, int(limit)))
        media_mode = media if media in ("all", "any", "user_image", "sticker") else "all"
        q_text = q.strip()

        with closing(self._connect()) as db:
            stats = db.execute(
                """
                SELECT COUNT(*) AS total_count,
                       SUM(CASE WHEN media_files != '' OR image_note != '' THEN 1 ELSE 0 END) AS image_turn_count,
                       SUM(CASE WHEN sticker != '' THEN 1 ELSE 0 END) AS sticker_turn_count
                FROM turns
                WHERE scope_key = ?
                """,
                (scope_key,),
            ).fetchone()
            total_count = int((stats["total_count"] if stats else 0) or 0)
            image_turn_count = int((stats["image_turn_count"] if stats else 0) or 0)
            sticker_turn_count = int((stats["sticker_turn_count"] if stats else 0) or 0)

            conds = ["scope_key = ?"]
            params: list[object] = [scope_key]
            if media_mode == "any":
                conds.append("(media_files != '' OR image_note != '' OR sticker != '')")
            elif media_mode == "user_image":
                conds.append("(media_files != '' OR image_note != '')")
            elif media_mode == "sticker":
                conds.append("sticker != ''")
            if q_text:
                like = f"%{q_text}%"
                conds.append("(content LIKE ? OR sender_label LIKE ? OR sticker LIKE ? OR image_note LIKE ?)")
                params.extend([like, like, like, like])
            where_sql = " AND ".join(conds)

            frow = db.execute(f"SELECT COUNT(*) AS cnt FROM turns WHERE {where_sql}", params).fetchone()
            filtered_count = int((frow["cnt"] if frow else 0) or 0)

            page_conds = list(conds)
            page_params = list(params)
            if before_id is not None and int(before_id) > 0:
                page_conds.append("id < ?")
                page_params.append(int(before_id))
            page_where = " AND ".join(page_conds)
            page_params.append(safe_limit + 1)
            rows = db.execute(
                f"""
                SELECT id, role, sender_id, sender_label, msg_id, reply_to_msg_id,
                       content, image_note, media_files, sticker, created_at
                FROM turns
                WHERE {page_where}
                ORDER BY id DESC
                LIMIT ?
                """,
                page_params,
            ).fetchall()

        has_more = len(rows) > safe_limit
        page_rows = rows[:safe_limit]
        next_before_id = int(page_rows[-1]["id"]) if (has_more and page_rows) else None
        items = [
            TurnRecord(
                role=r["role"],
                sender_id=r["sender_id"],
                sender_label=r["sender_label"],
                msg_id=r["msg_id"],
                reply_to_msg_id=r["reply_to_msg_id"],
                content=r["content"],
                image_note=r["image_note"],
                sticker=r["sticker"],
                created_at=r["created_at"],
                id=int(r["id"]),
                media_files=_parse_media_files(r["media_files"]),
            )
            for r in page_rows
        ]
        return {
            "items": items,
            "total_count": total_count,
            "filtered_count": filtered_count,
            "image_turn_count": image_turn_count,
            "sticker_turn_count": sticker_turn_count,
            "has_more": has_more,
            "next_before_id": next_before_id,
        }

    def list_scope_media_files(self, scope_key: str) -> list[str]:
        """列出指定作用域下历史记录引用的全部本地图片文件名。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT media_files FROM turns WHERE scope_key = ? AND media_files != ''",
                (scope_key,),
            ).fetchall()
        files: set[str] = set()
        for r in rows:
            files.update(_parse_media_files(r["media_files"]))
        return sorted(files)

    def all_referenced_media_files(self) -> set[str]:
        """返回全库所有轮次仍引用的本地图片文件名集合。"""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT media_files FROM turns WHERE media_files != ''").fetchall()
        files: set[str] = set()
        for r in rows:
            files.update(_parse_media_files(r["media_files"]))
        return files

    def sticker_file_map(self) -> dict[str, str]:
        """返回 {alias: file_name} 表情包文件映射（轻量单次查询）。"""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT alias, file_name FROM stickers").fetchall()
        return {str(r["alias"]): str(r["file_name"]) for r in rows}

    def turns_since_last_sticker(self, scope_key: str, *, scan_limit: int = 20) -> int | None:
        """统计该作用域最近连续多少次助手回复未发送表情包（从未发过返回 None）。"""
        with self._connection(readonly=True) as db:
            rows = db.execute(
                """
                SELECT sticker
                FROM turns
                WHERE scope_key = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, scan_limit),
            ).fetchall()
        gap = 0
        for r in rows:
            if (r["sticker"] or "").strip():
                return gap
            gap += 1
        return None

    def consecutive_sticker_turns(self, scope_key: str, *, scan_limit: int = 10) -> int:
        """统计该作用域最近连续多少次助手回复都发送了表情包，用于防连续刷屏硬保险。"""
        with self._connection(readonly=True) as db:
            rows = db.execute(
                """
                SELECT sticker
                FROM turns
                WHERE scope_key = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, scan_limit),
            ).fetchall()
        streak = 0
        for r in rows:
            if (r["sticker"] or "").strip():
                streak += 1
            else:
                break
        return streak

    def mark_last_assistant_undelivered(self, scope_key: str) -> bool:
        """当 QQ 网关发消息多次重试仍超时失败时，将最近一条助手轮次标注为未送达，避免上下文误以为已发成功。"""
        with closing(self._connect()) as db, db:
            row = db.execute(
                """
                SELECT id, content
                FROM turns
                WHERE scope_key = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT 1
                """,
                (scope_key,),
            ).fetchone()
            if not row:
                return False
            content = str(row["content"] or "")
            tag = "[QQ发送超时未送达] "
            if content.startswith(tag):
                return True
            db.execute(
                "UPDATE turns SET content = ?, sticker = '' WHERE id = ?",
                (tag + content, row["id"]),
            )
            return True

    # ---------- REFIDX 双向引用索引 ----------

    def save_ref(
        self,
        scope_key: str,
        *,
        msg_id: str,
        sender_label: str,
        content: str,
        image_note: str = "",
        created_at: float | None = None,
    ) -> None:
        if not msg_id:
            return
        ts = time.time() if created_at is None else float(created_at)
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO ref_index (
                    scope_key, msg_id, sender_label, content, image_note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (scope_key, msg_id, sender_label, content, image_note, ts),
            )

    def lookup_ref(self, scope_key: str, msg_id: str) -> RefEntry | None:
        if not msg_id:
            return None
        with self._connection(readonly=True) as db:
            row = db.execute(
                """
                SELECT scope_key, msg_id, sender_label, content, image_note, created_at
                FROM ref_index
                WHERE scope_key = ? AND msg_id = ?
                """,
                (scope_key, msg_id),
            ).fetchone()
        if not row:
            return None
        return RefEntry(
            scope_key=row["scope_key"],
            msg_id=row["msg_id"],
            sender_label=row["sender_label"],
            content=row["content"],
            image_note=row["image_note"],
            created_at=row["created_at"],
        )

    def resolve_refs_batch(self, scope_key: str, msg_ids: Sequence[str]) -> dict[str, dict]:
        """批量解析聊天记录引用的原消息元数据（供控制台渲染 QQ 引用卡片与点击跳转，零 N+1 查询）。"""
        unique_ids = list(dict.fromkeys(str(mid or "").strip() for mid in msg_ids if str(mid or "").strip()))
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        resolved: dict[str, dict] = {}
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT msg_id, sender_label, content, image_note, created_at, turn_id
                FROM ref_index
                WHERE scope_key = ? AND msg_id IN ({placeholders})
                """,
                (scope_key, *unique_ids),
            ).fetchall()
            for r in rows:
                resolved[r["msg_id"]] = {
                    "msg_id": r["msg_id"],
                    "turn_id": int(r["turn_id"] or 0),
                    "sender_label": str(r["sender_label"] or ""),
                    "content": str(r["content"] or ""),
                    "image_note": str(r["image_note"] or ""),
                    "created_at": float(r["created_at"] or 0.0),
                }
            # 若 ref_index 缺失记录或未填 turn_id/content，按 turns.msg_id 兜底补全一次
            missing_ids = [
                mid for mid in unique_ids
                if mid not in resolved or (not resolved[mid]["turn_id"] and not resolved[mid]["content"])
            ]
            if missing_ids:
                ph2 = ",".join("?" for _ in missing_ids)
                trows = db.execute(
                    f"""
                    SELECT id, msg_id, role, sender_label, content, image_note, created_at
                    FROM turns
                    WHERE scope_key = ? AND msg_id IN ({ph2})
                    ORDER BY id DESC
                    """,
                    (scope_key, *missing_ids),
                ).fetchall()
                for tr in trows:
                    mid = tr["msg_id"]
                    prev = resolved.get(mid)
                    if prev and prev.get("content") and prev.get("turn_id"):
                        continue
                    resolved[mid] = {
                        "msg_id": mid,
                        "turn_id": int(tr["id"]),
                        "sender_label": (prev or {}).get("sender_label") or str(tr["sender_label"] or tr["role"] or ""),
                        "content": (prev or {}).get("content") or str(tr["content"] or ""),
                        "image_note": (prev or {}).get("image_note") or str(tr["image_note"] or ""),
                        "created_at": (prev or {}).get("created_at") or float(tr["created_at"] or 0.0),
                    }
        return resolved

    # ---------- 30 秒同群同人图文聚合 ----------

    def discard_pending_media(self, scope_key: str, sender_id: str) -> None:
        self._pending_media.pop((scope_key, sender_id), None)

    def link_pending_media(
        self,
        scope_key: str,
        sender_id: str,
        *,
        text: str,
        image_urls: tuple[str, ...],
        now: float | None = None,
    ) -> tuple[str, tuple[str, ...], str]:
        """处理同群同人在 30 秒内分开发送的图片与提问。

        返回值 `(mode, merged_urls, merged_text)`:
        - `mode == "defer_image"`：纯发图且无挂起问题，先缓存图片等用户下一句提问。
        - `mode == "ready"`：可立即推理，已合并挂起图片或挂起问题。
        """
        ts = time.monotonic() if now is None else float(now)
        # 清理所有过期挂起项
        expired = [k for k, v in self._pending_media.items() if ts - v.created_at > self.media_window_sec]
        for k in expired:
            del self._pending_media[k]

        key = (scope_key, sender_id)
        pending = self._pending_media.get(key)
        clean_text = text.strip()

        # 情况 1：本条只有图片（没有明确文字提问）
        if image_urls and not clean_text:
            if pending and pending.kind == "question":
                del self._pending_media[key]
                return "ready", image_urls, pending.text
            merged = (
                tuple(dict.fromkeys((*pending.urls, *image_urls)))[:MAX_IMAGES]
                if (pending and pending.kind == "images")
                else tuple(dict.fromkeys(image_urls))[:MAX_IMAGES]
            )
            self._pending_media[key] = PendingMediaEntry(
                kind="images", urls=merged, text="", created_at=ts
            )
            return "defer_image", (), ""

        # 情况 2：本条有文字，且没有自带图片，但同群同人在窗口内刚发过纯图
        if clean_text and not image_urls and pending and pending.kind == "images":
            del self._pending_media[key]
            return "ready", pending.urls, clean_text

        # 情况 3：本条带图片又带文字，合并旧挂起图片并清理挂起项
        if image_urls and clean_text:
            self._pending_media.pop(key, None)
            merged = (
                tuple(dict.fromkeys((*pending.urls, *image_urls)))[:MAX_IMAGES]
                if (pending and pending.kind == "images")
                else tuple(dict.fromkeys(image_urls))[:MAX_IMAGES]
            )
            return "ready", merged, clean_text

        # 情况 4：本条是纯文字提问且有看图请求信号（例如“帮我看看刚才发的图”）但当前无图：
        # 不盲目拿别人的图，仅返回文本；若后续 30 秒内同人补发纯图，可接续。
        if clean_text:
            self._pending_media.pop(key, None)
        if clean_text and safe_detail(clean_text) and any(k in clean_text for k in ("看图", "看看图", "这张图", "刚才那张图", "上面的图", "我发的图")):
            self._pending_media[key] = PendingMediaEntry(
                kind="question", urls=(), text=clean_text, created_at=ts
            )
        return "ready", image_urls, clean_text

    def consume_pending_images(
        self,
        scope_key: str,
        sender_id: str,
        *,
        now: float | None = None,
    ) -> tuple[str, ...]:
        """原子取出并清理指定用户在聚合窗口内挂起的纯图片（过期或不存在则返回空元组）。"""
        ts = time.monotonic() if now is None else float(now)
        expired = [k for k, v in self._pending_media.items() if ts - v.created_at > self.media_window_sec]
        for k in expired:
            del self._pending_media[k]
        key = (scope_key, sender_id)
        pending = self._pending_media.get(key)
        if not pending or pending.kind != "images":
            return ()
        del self._pending_media[key]
        return pending.urls

    # ---------- 长期记忆（FTS5 + 中文 2-gram + 纠错） ----------

    def add_memory(
        self,
        scope_key: str,
        content: str,
        *,
        source: str = "learned",
        category: str = "group_note",
        supersedes_id: int | None = None,
        now: float | None = None,
        pinned: bool = False,
        trigger_tags: str = "",
        tier: int | str | None = None,
        importance: int | None = None,
        subject: str = "",
        pending_mythos: bool = False,
        tier_locked: bool = False,
        expires_at: float = 0.0,
    ) -> int | None:
        text = content.strip()
        if not text:
            return None
        clean_tags = (trigger_tags or "").strip()[:160]
        clean_subject = (subject or "").strip()[:40]
        if tier is None:
            resolved_tier = TIER_MYTHOS if pinned else TIER_OPUS
        else:
            resolved_tier = normalize_tier(tier, default=TIER_MYTHOS if pinned else TIER_OPUS)
        if pinned:
            resolved_tier = TIER_MYTHOS
        pin_flag = 1 if resolved_tier == TIER_MYTHOS else 0
        pending_flag = 0 if resolved_tier == TIER_MYTHOS else int(bool(pending_mythos))
        locked_flag = int(bool(tier_locked))
        eff_expires = 0.0 if resolved_tier == TIER_MYTHOS else max(0.0, float(expires_at or 0.0))
        imp_val = (
            default_importance_for_tier(resolved_tier)
            if importance is None
            else max(1, min(10, int(importance)))
        )
        ts = time.time() if now is None else float(now)
        toks = _tokenize_zh(f"{text} {clean_subject} {clean_tags}".strip())
        tok_set = set(_tokenize_zh(text).split())
        with closing(self._connect()) as db, db:
            dup = db.execute(
                "SELECT id FROM memories WHERE scope_key = ? AND status = 'active' AND content = ?",
                (scope_key, text),
            ).fetchone()
            if dup:
                return None
            # 近重复词元检测：防止自主学习反复写入高度雷同的记忆
            if len(text) >= 6 and tok_set:
                existing_rows = db.execute(
                    "SELECT content, tokens FROM memories WHERE scope_key = ? AND status = 'active' ORDER BY id DESC LIMIT 120",
                    (scope_key,),
                ).fetchall()
                for row in existing_rows:
                    existing_text = str(row["content"] or "").strip()
                    if len(existing_text) < 6 or has_new_detail(existing_text, text):
                        continue
                    if (len(text) >= 8 and len(existing_text) >= 8) and (
                        text in existing_text or existing_text in text
                    ):
                        return None
                    other_toks_str = _tokenize_zh(existing_text)
                    other_set = set(other_toks_str.split())
                    if not other_set:
                        continue
                    union_len = len(tok_set | other_set)
                    if union_len and (len(tok_set & other_set) / union_len) >= 0.78:
                        return None
            cur = db.execute(
                """
                INSERT INTO memories (
                    scope_key, source, category, content, tokens, status, supersedes_id,
                    pinned, trigger_tags, tier, importance, subject, recall_count, last_recalled_at, pending_mythos, tier_locked,
                    expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                """,
                (
                    scope_key, source, category, text, toks, supersedes_id,
                    pin_flag, clean_tags, resolved_tier, imp_val, clean_subject, pending_flag, locked_flag,
                    eff_expires, ts, ts,
                ),
            )
            mem_id = int(cur.lastrowid)
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (mem_id, scope_key, toks),
            )
            self._sync_memory_graph_edges(db, mem_id, scope_key, text, subject=clean_subject, trigger_tags=clean_tags)
            return mem_id

    def update_memory(
        self,
        scope_key: str,
        target_id: int,
        new_content: str,
        *,
        source: str = "learned",
        now: float | None = None,
        pinned: bool | None = None,
        trigger_tags: str | None = None,
        tier: int | str | None = None,
        importance: int | None = None,
        subject: str | None = None,
        pending_mythos: bool | None = None,
        tier_locked: bool | None = None,
        expires_at: float | None = None,
        respect_lock: bool = False,
    ) -> int | None:
        """将旧记忆标记为 superseded 并写入更正后的新记忆，绝不跨作用域修改。"""
        text = new_content.strip()
        if not text:
            return None
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as db, db:
            old = db.execute(
                """
                SELECT id, category, pinned, trigger_tags, tier, importance, subject,
                       recall_count, last_recalled_at, pending_mythos, tier_locked, expires_at
                FROM memories WHERE id = ? AND scope_key = ? AND status = 'active'
                """,
                (target_id, scope_key),
            ).fetchone()
            if not old or (respect_lock and (old["pinned"] or old["tier_locked"])):
                return None
            if db.execute("SELECT 1 FROM memories WHERE scope_key=? AND status='active' AND content=? AND id<>?",
                          (scope_key, text, target_id)).fetchone():
                return None  # 更正目标与另一个有效条目重复，保留原件，不能让约束异常中断回复
            old_tier = int(old["tier"]) if old["tier"] in (1, 2, 3) else (TIER_MYTHOS if old["pinned"] else TIER_OPUS)
            old_locked = bool(old["tier_locked"])
            # 若旧条目已被用户手动锁定且本次是 AI 自主更新，尊重用户手动锁定的层级与评分
            preserve_locked = (old_locked or bool(old["pinned"])) and source != "manual" and tier_locked is None
            if preserve_locked:
                next_tier = old_tier
            elif tier is not None:
                next_tier = normalize_tier(tier, default=old_tier)
            elif pinned is not None:
                next_tier = TIER_MYTHOS if pinned else (TIER_OPUS if old_tier == TIER_MYTHOS else old_tier)
            else:
                next_tier = old_tier
            next_pin = 1 if next_tier == TIER_MYTHOS else 0
            next_imp = (
                int(old["importance"] or default_importance_for_tier(next_tier))
                if (importance is None or preserve_locked)
                else max(1, min(10, int(importance)))
            )
            next_subject = (
                str(old["subject"] or "")
                if subject is None
                else subject.strip()[:40]
            )
            next_pending = (
                0 if (next_tier == TIER_MYTHOS or preserve_locked)
                else (int(bool(old["pending_mythos"])) if pending_mythos is None else int(bool(pending_mythos)))
            )
            next_locked = int(old_locked if tier_locked is None else bool(tier_locked))
            next_expires = (
                0.0 if next_tier == TIER_MYTHOS
                else (float(old["expires_at"] or 0.0) if expires_at is None else max(0.0, float(expires_at)))
            )
            next_tags = (
                str(old["trigger_tags"] or "")
                if trigger_tags is None
                else trigger_tags.strip()[:160]
            )
            db.execute(
                "UPDATE memories SET status = 'superseded', updated_at = ? WHERE id = ?",
                (ts, target_id),
            )
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (target_id,))
            db.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (target_id,))
            db.execute("DELETE FROM memory_graph_edges WHERE memory_id = ?", (target_id,))
            toks = _tokenize_zh(f"{text} {next_subject} {next_tags}".strip())
            cur = db.execute(
                """
                INSERT INTO memories (
                    scope_key, source, category, content, tokens, status, supersedes_id,
                    pinned, trigger_tags, tier, importance, subject, recall_count, last_recalled_at, pending_mythos, tier_locked,
                    expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope_key, source, old["category"], text, toks, target_id,
                    next_pin, next_tags, next_tier, next_imp, next_subject,
                    int(old["recall_count"] or 0), float(old["last_recalled_at"] or 0.0), next_pending, next_locked,
                    next_expires, ts, ts,
                ),
            )
            mem_id = int(cur.lastrowid)
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (mem_id, scope_key, toks),
            )
            self._sync_memory_graph_edges(db, mem_id, scope_key, text, subject=next_subject, trigger_tags=next_tags)
            return mem_id

    def set_memory_pin(
        self,
        scope_key: str,
        memory_id: int,
        *,
        pinned: bool | None = None,
        trigger_tags: str | None = None,
        tier: int | str | None = None,
        importance: int | None = None,
        subject: str | None = None,
        pending_mythos: bool | None = None,
        tier_locked: bool | None = None,
        expires_at: float | None = None,
        respect_lock: bool = False,
    ) -> MemoryRecord | None:
        """原地更新活跃记忆的层级（Mythos/Opus/Sonnet）、评分、主语、置顶、手动锁、有效期或触发词，不产生 superseded 历史版本。"""
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM memories WHERE id = ? AND scope_key = ? AND status = 'active'",
                (memory_id, scope_key),
            ).fetchone()
            if not row or (respect_lock and (row["pinned"] or row["tier_locked"])):
                return None
            old_tier = int(row["tier"]) if row["tier"] in (1, 2, 3) else (TIER_MYTHOS if row["pinned"] else TIER_OPUS)
            if tier is not None:
                next_tier = normalize_tier(tier, default=old_tier)
            elif pinned is not None:
                next_tier = TIER_MYTHOS if pinned else (TIER_OPUS if old_tier == TIER_MYTHOS else old_tier)
            else:
                next_tier = old_tier
            next_pin = 1 if next_tier == TIER_MYTHOS else 0
            if importance is not None:
                next_imp = max(1, min(10, int(importance)))
            elif tier is not None and next_tier != old_tier:
                next_imp = default_importance_for_tier(next_tier)
            else:
                next_imp = int(row["importance"] or default_importance_for_tier(next_tier))
            next_subject = str(row["subject"] or "") if subject is None else subject.strip()[:40]
            next_pending = (
                0 if next_tier == TIER_MYTHOS
                else (int(bool(row["pending_mythos"])) if pending_mythos is None else int(bool(pending_mythos)))
            )
            next_locked = int(bool(row["tier_locked"]) if tier_locked is None else bool(tier_locked))
            next_expires = (
                0.0 if next_tier == TIER_MYTHOS
                else (float(row["expires_at"] or 0.0) if expires_at is None else max(0.0, float(expires_at)))
            )
            next_tags = (
                str(row["trigger_tags"] or "")
                if trigger_tags is None
                else trigger_tags.strip()[:160]
            )
            toks = _tokenize_zh(f"{row['content']} {next_subject} {next_tags}".strip())
            # 自动调整重要度不会让几个月前的事实变成「今天刚更新」。
            ts = float(row["updated_at"]) if respect_lock else time.time()
            db.execute(
                """
                UPDATE memories
                SET pinned = ?, trigger_tags = ?, tier = ?, importance = ?, subject = ?,
                    pending_mythos = ?, tier_locked = ?, expires_at = ?, tokens = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_pin, next_tags, next_tier, next_imp, next_subject, next_pending, next_locked, next_expires, toks, ts, memory_id),
            )
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (memory_id, scope_key, toks),
            )
            self._sync_memory_graph_edges(
                db,
                memory_id,
                scope_key,
                str(row["content"] or ""),
                subject=next_subject,
                trigger_tags=next_tags,
            )
            updated = db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            return self._row_to_memory(updated) if updated else None

    def impression_candidates(self, scope_key: str) -> list[MemoryRecord]:
        """只取有限候选，给近期更新的普通细节留位置，避免常驻档案占满手账。"""
        with closing(self._connect()) as db:
            where = """SELECT * FROM memories WHERE scope_key = ? AND status = 'active'
                       AND (expires_at <= 0 OR expires_at > ?) """
            args = (scope_key, time.time())
            ranked = db.execute(where + "ORDER BY tier, importance DESC, updated_at DESC, id DESC LIMIT 48",
                                args).fetchall()
            recent = db.execute(where + "ORDER BY updated_at DESC, id DESC LIMIT 24", args).fetchall()
        rows = [r for r in ranked if r["pinned"] or r["tier"] == 1][:12] + recent[:6] + ranked + recent[6:]
        return [self._row_to_memory(r) for r in {r["id"]: r for r in rows}.values()]

    def list_pinned_memories(self, scope_key: str, *, limit: int = 12) -> list[MemoryRecord]:
        """列出指定作用域的 Mythos 核心常驻记忆（tier = 1 / pinned = 1）。"""
        with self._connection(readonly=True) as db:
            rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_key = ? AND status = 'active' AND (tier = 1 OR pinned = 1)
                ORDER BY importance DESC, updated_at DESC, id DESC
                LIMIT ?
                """,
                (scope_key, limit),
            ).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def list_non_pinned_active_memories(
        self,
        scope_key: str,
        *,
        exclude_ids: Iterable[int] = (),
        limit: int = 40,
        now_ts: float | None = None,
    ) -> list[MemoryRecord]:
        """有界按索引列出未过期、非置顶活跃记忆，避免每轮无命中时全表扫描 memories。"""
        if limit <= 0:
            return []
        exclude_set = {int(x) for x in exclude_ids if int(x) > 0}
        ts = time.time() if now_ts is None else float(now_ts)
        fetch_limit = max(1, int(limit)) + len(exclude_set)
        with self._connection(readonly=True) as db:
            rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_key = ? AND status = 'active'
                  AND pinned = 0 AND tier != 1
                  AND (expires_at <= 0 OR expires_at > ?)
                ORDER BY tier ASC, importance DESC, updated_at DESC, id DESC
                LIMIT ?
                """,
                (scope_key, ts, fetch_limit),
            ).fetchall()
        out: list[MemoryRecord] = []
        for r in rows:
            rec = self._row_to_memory(r)
            if rec.id in exclude_set:
                continue
            out.append(rec)
            if len(out) >= limit:
                break
        return out

    def count_pinned_memories(self, scope_key: str, *, status: str = "active") -> int:
        """统计指定作用域 Mythos 核心记忆条数。"""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE scope_key = ? AND status = ? AND (tier = 1 OR pinned = 1)",
                (scope_key, status),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def count_memories_by_tier(self, scope_key: str, *, status: str = "active") -> dict[str, int]:
        """统计指定作用域 Mythos / Opus / Sonnet 及待确认 Mythos 候选条数。"""
        counts = {"mythos": 0, "opus": 0, "sonnet": 0, "pending_mythos": 0}
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT tier, pending_mythos, COUNT(*) AS cnt
                FROM memories
                WHERE scope_key = ? AND status = ?
                GROUP BY tier, pending_mythos
                """,
                (scope_key, status),
            ).fetchall()
        for r in rows:
            t = int(r["tier"] or TIER_OPUS)
            cnt = int(r["cnt"] or 0)
            name = TIER_NAMES.get(t, "opus")
            counts[name] = counts.get(name, 0) + cnt
            if int(r["pending_mythos"] or 0) and t != TIER_MYTHOS:
                counts["pending_mythos"] += cnt
        return counts

    def get_tier_classified_at(self, scope_key: str) -> float:
        """读取指定作用域上次完成自动/手动分级的时间戳（0 表示从未分级）。"""
        raw = self.get_kv(f"memory_tier_classified_at:{scope_key}")
        if not raw:
            return 0.0
        try:
            return float(raw)
        except ValueError:
            return 0.0

    def set_tier_classified_at(self, scope_key: str, ts: float | None = None) -> None:
        self.set_kv(f"memory_tier_classified_at:{scope_key}", f"{time.time() if ts is None else float(ts):.3f}")

    def count_unlocked_memories(self, scope_key: str) -> int:
        """统计指定作用域可参与自动分级的未锁定活跃记忆条数。"""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE scope_key = ? AND status = 'active' AND tier_locked = 0 AND pinned = 0",
                (scope_key,),
            ).fetchone()
        return int(row["cnt"] or 0) if row else 0

    def apply_memory_op(self, scope_key: str, op: dict, *, default_subject: str = "") -> int | None:
        """执行模型产出的记忆增/改指令：全自动直通落位 Mythos/Opus/Sonnet（遵守单作用域 12 槽 Mythos 上限，超槽转待确认提醒）。"""
        action = (op or {}).get("action", "none")
        content = str((op or {}).get("content", "")).strip()
        target_id = (op or {}).get("target_id")
        tags = clean_tags((op or {}).get("trigger_tags"))
        raw_tier = (op or {}).get("tier")
        requested_tier = normalize_tier(raw_tier, default=TIER_OPUS) if raw_tier is not None else TIER_OPUS
        raw_imp = (op or {}).get("importance")
        imp = int(raw_imp) if isinstance(raw_imp, int) and not isinstance(raw_imp, bool) else None
        subject = str((op or {}).get("subject") or default_subject or "").strip()[:40]

        raw_exp_days = (op or {}).get("expires_in_days")
        raw_exp_at = (op or {}).get("expires_at")
        eff_expires_at = 0.0
        if isinstance(raw_exp_at, (int, float)) and not isinstance(raw_exp_at, bool) and float(raw_exp_at) > 0:
            eff_expires_at = float(raw_exp_at)
        elif isinstance(raw_exp_days, int) and not isinstance(raw_exp_days, bool) and 1 <= raw_exp_days <= 365:
            eff_expires_at = time.time() + raw_exp_days * 86400.0

        # 全自动直通策略：Mythos 未满 12 槽直接落位生效；满 12 槽后自动落为 Opus★8+pending_mythos 防挤爆常驻位
        pending_mythos = False
        effective_tier = requested_tier
        if requested_tier == TIER_MYTHOS:
            cur_mythos = self.count_pinned_memories(scope_key, status="active")
            if cur_mythos < MAX_MYTHOS_PER_SCOPE:
                effective_tier = TIER_MYTHOS
                pending_mythos = False
                imp = max(9, imp or 9)
                eff_expires_at = 0.0
            else:
                effective_tier = TIER_OPUS
                pending_mythos = True
                imp = max(8, imp or 8)
        elif imp is None:
            imp = default_importance_for_tier(effective_tier)

        if action == "add" and content:
            return self.add_memory(
                scope_key,
                content,
                source="learned",
                category="group_note",
                tier=effective_tier,
                importance=imp,
                subject=subject,
                trigger_tags=tags,
                pending_mythos=pending_mythos,
                expires_at=eff_expires_at,
            )
        if action == "update" and content and type(target_id) is int and 0 < target_id < 2**63:
            return self.update_memory(
                scope_key,
                target_id,
                content,
                source="learned",
                tier=effective_tier if raw_tier is not None else None,
                importance=imp if raw_imp is not None else None,
                subject=subject if op.get("subject") else None,
                trigger_tags=tags or None,
                pending_mythos=pending_mythos if pending_mythos else None,
                expires_at=eff_expires_at if (raw_exp_at is not None or raw_exp_days is not None) else None,
            )
        if action == "archive" and type(target_id) is int and 0 < target_id < 2**63:
            log_id = self.apply_consolidation_archive(
                scope_key,
                target_id,
                reason=content or "对话中确认已过期或失效",
                respect_lock=True,
            )
            return target_id if log_id is not None else None
        return None

    def record_memory_recalls(
        self,
        scope_key: str,
        memory_ids: Sequence[int],
        *,
        now: float | None = None,
    ) -> list[int]:
        """记录本轮被召回记忆的命中次数与时间；Sonnet 细节若跨天累计被回忆 ≥ 3 次，自动晋升为 Opus。"""
        unique_ids = [int(mid) for mid in dict.fromkeys(memory_ids) if int(mid) > 0]
        if not unique_ids:
            return []
        ts = time.time() if now is None else float(now)
        promoted: list[int] = []
        with closing(self._connect()) as db, db:
            for mid in unique_ids:
                row = db.execute(
                    "SELECT tier, importance, recall_count, last_recalled_at, tier_locked FROM memories WHERE id = ? AND scope_key = ? AND status = 'active'",
                    (mid, scope_key),
                ).fetchone()
                if not row:
                    continue
                cur_tier = int(row["tier"] or TIER_OPUS)
                cur_imp = int(row["importance"] or default_importance_for_tier(cur_tier))
                cur_cnt = int(row["recall_count"] or 0)
                last_at = float(row["last_recalled_at"] or 0.0)
                next_cnt = cur_cnt + 1
                next_tier = cur_tier
                next_imp = cur_imp
                # 跨天回温（距上次命中 ≥ 18 小时）且累计命中 ≥ 3 次：Sonnet 自动晋升为 Opus
                if cur_tier == TIER_SONNET and not row["tier_locked"] and next_cnt >= 3 and (last_at > 0 and (ts - last_at) >= 18 * 3600):
                    next_tier = TIER_OPUS
                    next_imp = max(cur_imp, 5)
                    promoted.append(mid)
                db.execute(
                    "UPDATE memories SET tier = ?, importance = ?, recall_count = ?, last_recalled_at = ? WHERE id = ?",
                    (next_tier, next_imp, next_cnt, ts, mid),
                )
        return promoted

    def import_legacy(self, scope_key: str, items: Iterable[tuple[str, str]]) -> int:
        """幂等导入历史记忆列表 `[(category, content), ...]`。"""
        inserted = 0
        for category, content in items:
            if self.add_memory(scope_key, content, source="legacy", category=category) is not None:
                inserted += 1
        return inserted

    def search_memories(
        self,
        scope_key: str,
        query_text: str,
        *,
        limit: int = 8,
        exclude_ids: Iterable[int] = (),
    ) -> list[MemoryRecord]:
        """严格按 scope_key 检索相关性最高的未过期活跃记忆，支持去重与最新记忆保底。"""
        exclude_set = set(exclude_ids)
        terms = _extract_query_terms(query_text)
        picked_ids: list[int] = []
        records_by_id: dict[int, MemoryRecord] = {}
        fetch_limit = limit + len(exclude_set)
        now_ts = time.time()

        with self._connection(readonly=True) as db:
            # 1) FTS5 召回（OR 组合 2-gram 与英文词，按 bm25 排序）
            if terms:
                fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms[:24])
                try:
                    fts_rows = db.execute(
                        """
                        SELECT m.*
                        FROM memories_fts f
                        CROSS JOIN memories m ON m.id = f.memory_id
                        WHERE f.scope_key = ? AND m.scope_key = ? AND m.status = 'active'
                          AND (m.expires_at <= 0 OR m.expires_at > ?)
                          AND memories_fts MATCH ?
                        ORDER BY bm25(memories_fts), m.id DESC
                        LIMIT ?
                        """,
                        (scope_key, scope_key, now_ts, fts_query, fetch_limit),
                    ).fetchall()
                    for r in fts_rows:
                        rec = self._row_to_memory(r)
                        if rec.id in exclude_set:
                            continue
                        records_by_id[rec.id] = rec
                        if rec.id not in picked_ids:
                            picked_ids.append(rec.id)
                except sqlite3.OperationalError:
                    pass

            # 2) 保底携带最新 3 条本作用域新学或手动新增记忆（避免刚教的新梗或约定在短问句中漏召回）
            learned_rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_key = ? AND status = 'active' AND source IN ('learned', 'manual')
                  AND (expires_at <= 0 OR expires_at > ?)
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (scope_key, now_ts, 3 + len(exclude_set)),
            ).fetchall()
            added_learned = 0
            for r in learned_rows:
                rec = self._row_to_memory(r)
                if rec.id in exclude_set:
                    continue
                records_by_id[rec.id] = rec
                if rec.id not in picked_ids:
                    picked_ids.append(rec.id)
                added_learned += 1
                if added_learned >= 3:
                    break

            # 3) 若仍不足 limit，按最近更新补足最多 min(3, limit) 条（避免空记忆时冷场，同时控制数量）
            if len(picked_ids) < min(3, limit):
                recent_rows = db.execute(
                    """
                    SELECT * FROM memories
                    WHERE scope_key = ? AND status = 'active'
                      AND (expires_at <= 0 OR expires_at > ?)
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (scope_key, now_ts, min(3, limit) + len(exclude_set)),
                ).fetchall()
                for r in recent_rows:
                    rec = self._row_to_memory(r)
                    if rec.id in exclude_set:
                        continue
                    records_by_id[rec.id] = rec
                    if rec.id not in picked_ids:
                        picked_ids.append(rec.id)

        return [records_by_id[mid] for mid in picked_ids[:limit]]

    def search_memories_for_draft(
        self,
        scope_key: str,
        draft_text: str,
        *,
        exclude_ids: Iterable[int] = (),
        limit: int = 6,
    ) -> list[MemoryRecord]:
        """仅基于草稿文本做严格 FTS5 匹配（不保底补位），用于精准探测主轮漏召回记忆。"""
        with self._connection(readonly=True) as db:
            return self._lexical_candidates(db, scope_key, draft_text, set(exclude_ids), limit)

    def _lexical_candidates(self, db: sqlite3.Connection, scope_key: str, query: str,
                            exclude_set: set[int], limit: int) -> list[MemoryRecord]:
        terms = _extract_query_terms(query)
        if not terms or limit <= 0:
            return []
        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms[:24])
        results: list[MemoryRecord] = []
        try:
            fts_rows = db.execute(
                """
                SELECT m.*
                FROM memories_fts f
                CROSS JOIN memories m ON m.id = f.memory_id
                WHERE f.scope_key = ? AND m.scope_key = ? AND m.status = 'active'
                  AND (m.expires_at <= 0 OR m.expires_at > ?)
                  AND memories_fts MATCH ?
                ORDER BY bm25(memories_fts), m.pinned DESC, m.id DESC
                LIMIT ?
                """,
                (scope_key, scope_key, time.time(), fts_query, limit + len(exclude_set)),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        for r in fts_rows:
            rec = self._row_to_memory(r)
            if rec.id in exclude_set:
                continue
            results.append(rec)
            if len(results) >= limit:
                break
        return results

    def list_memories(
        self,
        scope_key: str,
        *,
        status: str = "active",
        source: str = "",
        only_pinned: bool = False,
        tier: int | None = None,
        only_pending_mythos: bool = False,
    ) -> list[MemoryRecord]:
        """按层级（Mythos→Opus→Sonnet）、待确认候选优先、重要度与最近更新倒序列出记忆。"""
        clean_source = source.strip()
        pin_only = only_pinned or clean_source in ("pinned", "mythos")
        sql = "SELECT * FROM memories WHERE scope_key = ? AND status = ?"
        params: list[object] = [scope_key, status]
        if only_pending_mythos or clean_source == "pending_mythos":
            sql += " AND pending_mythos = 1 AND tier != 1"
        elif pin_only or tier == TIER_MYTHOS:
            sql += " AND (tier = 1 OR pinned = 1)"
        elif tier in (TIER_OPUS, TIER_SONNET):
            sql += " AND tier = ?"
            params.append(int(tier))
        elif clean_source == "opus":
            sql += " AND tier = 2"
        elif clean_source == "sonnet":
            sql += " AND tier = 3"
        elif clean_source:
            sql += " AND source = ?"
            params.append(clean_source)
        sql += " ORDER BY tier ASC, pending_mythos DESC, importance DESC, updated_at DESC, id DESC"
        with closing(self._connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def count_memories_by_source(self, scope_key: str, *, status: str = "active") -> dict[str, int]:
        """统计指定作用域各来源活跃记忆条数。"""
        counts = {"all": 0, "learned": 0, "manual": 0, "legacy": 0, "consolidated": 0}
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT source, COUNT(*) AS cnt FROM memories WHERE scope_key = ? AND status = ? GROUP BY source",
                (scope_key, status),
            ).fetchall()
        for r in rows:
            cnt = int(r["cnt"])
            counts["all"] += cnt
            src = str(r["source"] or "")
            if src in counts:
                counts[src] += cnt
        return counts

    def archive_memory(self, scope_key: str, memory_id: int) -> bool:
        """将记忆标记为 archived 并移出检索索引。"""
        ts = time.time()
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "UPDATE memories SET status = 'archived', updated_at = ? WHERE id = ? AND scope_key = ? AND status = 'active'",
                (ts, memory_id, scope_key),
            )
            if not cur.rowcount:
                return False
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
            db.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (memory_id,))
            db.execute("DELETE FROM memory_graph_edges WHERE memory_id = ?", (memory_id,))
            return bool(cur.rowcount)

    def window_memories_current(self, scope_key: str, versions: dict[int, tuple[float, int, int]]) -> bool:
        """只检查已展示记录的版本、层级和有效期，不读取聊天或记忆正文。"""
        if not versions:
            return True
        ids = tuple(versions)
        with self._connection(readonly=True) as db:
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(
                    f"""SELECT id, updated_at, tier, importance FROM memories
                        WHERE scope_key = ? AND status = 'active' AND id IN ({placeholders})
                        AND (expires_at <= 0 OR expires_at > ?)""",
                    (scope_key, *batch, time.time()),
                ).fetchall()
                if len(rows) != len(batch) or any(tuple(row)[1:] != versions[row["id"]] for row in rows):
                    return False
        return True

    def get_memory_by_id(self, scope_key: str, memory_id: int) -> MemoryRecord | None:
        """按作用域与 ID 获取单条记忆（含 active / superseded / archived）。"""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM memories WHERE id = ? AND scope_key = ?",
                (int(memory_id), scope_key),
            ).fetchone()
        return self._row_to_memory(row) if row else None

    def get_memory_history(self, scope_key: str, memory_id: int, *, limit: int = 12) -> list[MemoryRecord]:
        """沿着 supersedes_id 链路追溯单条记忆的完整更新版本历史（最新在前）。"""
        max_len = max(1, min(30, int(limit)))
        with closing(self._connect()) as db:
            cur_row = db.execute(
                "SELECT * FROM memories WHERE id = ? AND scope_key = ?",
                (int(memory_id), scope_key),
            ).fetchone()
            if not cur_row:
                return []
            # 先顺着后继走到最新版本（若用户点击的是旧版 id）
            head = cur_row
            seen_fwd: set[int] = {int(head["id"])}
            while len(seen_fwd) < max_len:
                nxt = db.execute(
                    "SELECT * FROM memories WHERE scope_key = ? AND supersedes_id = ? ORDER BY id DESC LIMIT 1",
                    (scope_key, int(head["id"])),
                ).fetchone()
                if not nxt or int(nxt["id"]) in seen_fwd:
                    break
                head = nxt
                seen_fwd.add(int(head["id"]))

            chain: list[MemoryRecord] = [self._row_to_memory(head)]
            seen_back: set[int] = {int(head["id"])}
            prev_id = head["supersedes_id"]
            while prev_id is not None and len(chain) < max_len:
                pid = int(prev_id)
                if pid in seen_back:
                    break
                row = db.execute(
                    "SELECT * FROM memories WHERE id = ? AND scope_key = ?",
                    (pid, scope_key),
                ).fetchone()
                if not row:
                    break
                chain.append(self._row_to_memory(row))
                seen_back.add(pid)
                prev_id = row["supersedes_id"]
            return chain

    def list_inactive_memories(
        self,
        scope_key: str,
        *,
        status: str = "",
        limit: int = 80,
    ) -> list[MemoryRecord]:
        """列出已替换（superseded）或已归档（archived）的历史记忆。"""
        clean_st = (status or "").strip().lower()
        with closing(self._connect()) as db:
            if clean_st in ("superseded", "archived"):
                rows = db.execute(
                    "SELECT * FROM memories WHERE scope_key = ? AND status = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (scope_key, clean_st, max(1, int(limit))),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM memories WHERE scope_key = ? AND status IN ('superseded', 'archived') ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (scope_key, max(1, int(limit))),
                ).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def count_inactive_memories(self, scope_key: str) -> dict[str, int]:
        """统计已替换与已归档记忆条数。"""
        out = {"superseded": 0, "archived": 0, "total": 0}
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT status, COUNT(*) AS cnt FROM memories WHERE scope_key = ? AND status IN ('superseded', 'archived') GROUP BY status",
                (scope_key,),
            ).fetchall()
        for r in rows:
            st = str(r["status"] or "")
            cnt = int(r["cnt"] or 0)
            if st in out:
                out[st] = cnt
                out["total"] += cnt
        return out

    def restore_memory(
        self,
        scope_key: str,
        memory_id: int,
        *,
        clear_expiry: bool = True,
        supersede_active_id: int | None = None,
        now: float | None = None,
    ) -> MemoryRecord | None:
        """将已归档或已替换的记忆安全恢复为 active 并重建 FTS5 与图谱索引；回退版本链时可同步归档被替代的新版。"""
        ts = time.time() if now is None else float(now)
        mid = int(memory_id)
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM memories WHERE id = ? AND scope_key = ? AND status IN ('archived', 'superseded')",
                (mid, scope_key),
            ).fetchone()
            if not row:
                return None
            # 若从版本演进链回退旧版，同步将当前生效的新版软归档，避免新旧两版并存
            if supersede_active_id is not None and int(supersede_active_id) != mid:
                cur_id = int(supersede_active_id)
                cur_active = db.execute(
                    "SELECT id FROM memories WHERE id = ? AND scope_key = ? AND status = 'active'",
                    (cur_id, scope_key),
                ).fetchone()
                if cur_active:
                    db.execute("UPDATE memories SET status = 'archived', updated_at = ? WHERE id = ?", (ts, cur_id))
                    db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (cur_id,))
                    db.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (cur_id,))
                    db.execute("DELETE FROM memory_graph_edges WHERE memory_id = ?", (cur_id,))
            # 若存在完全相同内容的活跃记忆，直接返回该活跃条避免唯一约束冲突
            dup = db.execute(
                "SELECT * FROM memories WHERE scope_key = ? AND status = 'active' AND content = ?",
                (scope_key, row["content"]),
            ).fetchone()
            if dup:
                return self._row_to_memory(dup)
            cur_exp = float(row["expires_at"] or 0.0)
            next_exp = 0.0 if (clear_expiry and cur_exp > 0 and cur_exp <= ts) else cur_exp
            toks = _tokenize_zh(f"{row['content']} {row['subject'] or ''} {row['trigger_tags'] or ''}".strip())
            db.execute(
                "UPDATE memories SET status = 'active', expires_at = ?, tokens = ?, updated_at = ? WHERE id = ?",
                (next_exp, toks, ts, mid),
            )
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (mid,))
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (mid, scope_key, toks),
            )
            self._sync_memory_graph_edges(
                db,
                mid,
                scope_key,
                str(row["content"] or ""),
                subject=str(row["subject"] or ""),
                trigger_tags=str(row["trigger_tags"] or ""),
            )
            updated = db.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
            return self._row_to_memory(updated) if updated else None

    def sweep_expired_memories(self, scope_key: str = "", *, now: float | None = None) -> list[dict]:
        """自动软归档所有已过有效期的非置顶、未锁定活跃记忆，并写入可撤销整理日志。"""
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as db:
            if scope_key:
                rows = db.execute(
                    """
                    SELECT id, scope_key, content, expires_at FROM memories
                    WHERE scope_key = ? AND status = 'active'
                      AND pinned = 0 AND tier_locked = 0
                      AND expires_at > 0 AND expires_at <= ?
                    ORDER BY expires_at ASC
                    LIMIT 100
                    """,
                    (scope_key, ts),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT id, scope_key, content, expires_at FROM memories
                    WHERE status = 'active'
                      AND pinned = 0 AND tier_locked = 0
                      AND expires_at > 0 AND expires_at <= ?
                    ORDER BY expires_at ASC
                    LIMIT 100
                    """,
                    (ts,),
                ).fetchall()
        swept: list[dict] = []
        for r in rows:
            mid = int(r["id"])
            sk = str(r["scope_key"])
            log_id = self.apply_consolidation_archive(
                sk,
                mid,
                reason="临时记忆到期自动归档",
                respect_lock=True,
                now=ts,
            )
            if log_id is not None:
                swept.append({
                    "id": mid,
                    "scope_key": sk,
                    "content": str(r["content"]),
                    "log_id": log_id,
                })
        return swept

    def enqueue_memory_reconcile(self, scope_key: str, memory_id: int) -> bool:
        """队列只存本地行号和重试信息。取消、覆盖还原或删除原记忆时同步移除。"""
        with closing(self._connect()) as db, db:
            return db.execute(
                """INSERT OR IGNORE INTO memory_reconcile_queue(memory_id)
                   SELECT id FROM memories WHERE scope_key=? AND id=? AND status='active'
                   AND pinned=0 AND tier_locked=0 AND category!='entity_dossier'""",
                (scope_key, memory_id),
            ).rowcount > 0

    def due_memory_reconciles(self, scope_key: str, *, now: float, limit: int = 3) -> list[tuple[str, int]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT m.scope_key, m.id FROM memory_reconcile_queue q JOIN memories m ON m.id=q.memory_id
                   WHERE q.retry_at<=? AND (?='' OR m.scope_key=?)
                   ORDER BY q.retry_at, q.memory_id LIMIT ?""", (now, scope_key, scope_key, limit),
            )
            return [(r[0], r[1]) for r in rows]

    def finish_memory_reconcile(self, memory_id: int, *, failed_at: float | None = None) -> None:
        with closing(self._connect()) as db, db:
            if failed_at is None:
                db.execute("DELETE FROM memory_reconcile_queue WHERE memory_id=?", (memory_id,))
            else:
                # 失败延后 15 分钟起重试，最长 6 小时，不阻塞其他条目。
                db.execute(
                    """UPDATE memory_reconcile_queue SET retry_at=? + MIN(21600, 900 * (1 << MIN(attempts, 5))),
                       attempts=attempts+1 WHERE memory_id=?""", (failed_at, memory_id),
                )

    def pending_memory_reconciles(self, scope_key: str, *, now: float) -> tuple[int, int]:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT COUNT(*), COUNT(CASE WHEN q.retry_at>? THEN 1 END)
                   FROM memory_reconcile_queue q JOIN memories m ON m.id=q.memory_id
                   WHERE m.scope_key=?""", (now, scope_key),
            ).fetchone()
            return row[0], row[1]

    def find_similar_memories_for_reconcile(
        self,
        scope_key: str,
        content: str,
        query_vec: array.array | None = None,
        *,
        model: str = "",
        dim: int = 0,
        exclude_ids: Iterable[int] = (),
        before_id: int | None = None,
        subject: str = "",
        min_vec_score: float = 0.62,
        min_token_jaccard: float = 0.34,
        include_protected: bool = False,
        limit: int = 5,
    ) -> list[tuple[MemoryRecord, float]]:
        """查找同作用域内语义或词面高度相关的活跃记忆（供后台 Mem0 对账与前端新增相似提醒共用）。"""
        clean = (content or "").strip()
        if not clean:
            return []
        exclude_set = {int(x) for x in exclude_ids if int(x) > 0}
        norm_subj = (subject or "").strip().casefold()
        q_toks = set(_tokenize_zh(clean).split())
        q_ents = {e for e, _w in extract_entity_nodes(clean, subject=subject)}
        lock_clause = "" if include_protected else " AND m.pinned = 0 AND m.tier_locked = 0 AND m.category != 'entity_dossier'"

        scored: dict[int, tuple[MemoryRecord, float]] = {}
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT m.*, v.vec AS v_vec
                FROM memories m
                LEFT JOIN memory_vectors v
                  ON v.memory_id = m.id AND v.model = ? AND v.dim = ?
                WHERE m.scope_key = ? AND m.status = 'active'{lock_clause} AND (? IS NULL OR m.id < ?)
                ORDER BY m.updated_at DESC, m.id DESC
                LIMIT 260
                """,
                (model, int(dim), scope_key, before_id, before_id),
            ).fetchall()
            for r in rows:
                mid = int(r["id"])
                if mid in exclude_set:
                    continue
                rec = self._row_to_memory(r)
                rec_subj = (rec.subject or "").strip().casefold()
                if norm_subj and rec_subj and rec_subj != norm_subj:
                    continue
                best = 0.0
                if query_vec is not None and len(query_vec) and r["v_vec"] is not None:
                    v_sim = cosine_dot(query_vec, unpack_vector(r["v_vec"]))
                    if v_sim >= min_vec_score:
                        best = max(best, v_sim)
                if q_toks:
                    r_toks = set(_tokenize_zh(rec.content).split())
                    if r_toks:
                        union_n = len(q_toks | r_toks)
                        jacc = (len(q_toks & r_toks) / union_n) if union_n else 0.0
                        contain = (
                            0.78
                            if (len(clean) >= 6 and len(rec.content) >= 6 and (clean in rec.content or rec.content in clean))
                            else 0.0
                        )
                        tok_score = max(jacc, contain)
                        if tok_score >= min_token_jaccard:
                            best = max(best, min(0.95, tok_score + 0.12))
                if q_ents and best < min_vec_score:
                    r_ents = {e for e, _w in extract_entity_nodes(rec.content, subject=rec.subject, trigger_tags=rec.trigger_tags)}
                    shared_ents = q_ents & r_ents
                    if len(shared_ents) >= 2:
                        ent_score = min(0.82, 0.56 + 0.08 * len(shared_ents))
                        best = max(best, ent_score)
                if best > 0:
                    scored[mid] = (rec, round(best, 4))
        ranked = sorted(scored.values(), key=lambda pair: (-pair[1], -pair[0].updated_at, -pair[0].id))
        return ranked[: max(1, int(limit))]

    def find_similar_memory_clusters(
        self,
        scope_key: str,
        *,
        model: str = "",
        dim: int = 0,
        min_vec_score: float = 0.66,
        min_token_jaccard: float = 0.40,
        limit_groups: int = 8,
    ) -> list[list[MemoryRecord]]:
        """零 LLM 快速扫描同作用域内高度相似/疑似重复的非置顶未锁定记忆分组。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT m.*, v.vec AS v_vec
                FROM memories m
                LEFT JOIN memory_vectors v
                  ON v.memory_id = m.id AND v.model = ? AND v.dim = ?
                WHERE m.scope_key = ? AND m.status = 'active'
                  AND m.pinned = 0 AND m.tier_locked = 0
                  AND m.category != 'entity_dossier'
                ORDER BY m.updated_at DESC, m.id DESC
                LIMIT 220
                """,
                (model, int(dim), scope_key),
            ).fetchall()
        entries: list[tuple[MemoryRecord, array.array, set[str]]] = []
        for r in rows:
            rec = self._row_to_memory(r)
            vec = unpack_vector(r["v_vec"]) if r["v_vec"] is not None else array.array("f")
            toks = set(_tokenize_zh(rec.content).split())
            entries.append((rec, vec, toks))

        used: set[int] = set()
        groups: list[list[MemoryRecord]] = []
        n = len(entries)
        for i in range(n):
            rec_i, vec_i, toks_i = entries[i]
            if rec_i.id in used:
                continue
            subj_i = (rec_i.subject or "").strip().casefold()
            grp: list[MemoryRecord] = [rec_i]
            for j in range(i + 1, n):
                if len(grp) >= 6:
                    break
                rec_j, vec_j, toks_j = entries[j]
                if rec_j.id in used:
                    continue
                subj_j = (rec_j.subject or "").strip().casefold()
                if subj_i and subj_j and subj_i != subj_j:
                    continue
                sim_hit = False
                if vec_i and vec_j and len(vec_i) == len(vec_j):
                    if cosine_dot(vec_i, vec_j) >= min_vec_score:
                        sim_hit = True
                if not sim_hit and toks_i and toks_j:
                    union_n = len(toks_i | toks_j)
                    if union_n and (len(toks_i & toks_j) / union_n) >= min_token_jaccard:
                        sim_hit = True
                if sim_hit:
                    grp.append(rec_j)
                    used.add(rec_j.id)
            if len(grp) >= 2:
                used.add(rec_i.id)
                groups.append(grp)
                if len(groups) >= max(1, int(limit_groups)):
                    break
        return groups

    def clear_turns(self, scope_key: str) -> int:
        """清空指定作用域的短期对话轮次、历史情景切片与滚动前情摘要。"""
        with closing(self._connect()) as db, db:
            cur = db.execute("DELETE FROM turns WHERE scope_key = ?", (scope_key,))
            db.execute("DELETE FROM turn_episodes WHERE scope_key = ?", (scope_key,))
            db.execute("DELETE FROM ref_index WHERE scope_key = ?", (scope_key,))
            db.execute("DELETE FROM session_summaries WHERE scope_key = ?", (scope_key,))
            return int(cur.rowcount)

    def list_scopes(self) -> list[dict]:
        """汇总所有已出现会话作用域的记忆数（含新学数）与轮次数，按最近活跃倒序排列。"""
        with closing(self._connect()) as db:
            mem_rows = db.execute(
                """
                SELECT scope_key,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN source = 'learned' THEN 1 ELSE 0 END) AS learned_cnt,
                       MAX(updated_at) AS latest_at
                FROM memories
                WHERE status = 'active'
                GROUP BY scope_key
                """
            ).fetchall()
            turn_rows = db.execute(
                """
                SELECT scope_key,
                       COUNT(*) AS cnt,
                       MAX(created_at) AS latest_at
                FROM turns
                GROUP BY scope_key
                """
            ).fetchall()
        merged: dict[str, dict] = {}
        for r in mem_rows:
            merged[r["scope_key"]] = {
                "scope_key": r["scope_key"],
                "memories": int(r["cnt"]),
                "learned_memories": int(r["learned_cnt"] or 0),
                "turns": 0,
                "latest_at": float(r["latest_at"] or 0.0),
            }
        for r in turn_rows:
            entry = merged.setdefault(
                r["scope_key"],
                {
                    "scope_key": r["scope_key"],
                    "memories": 0,
                    "learned_memories": 0,
                    "turns": 0,
                    "latest_at": 0.0,
                },
            )
            entry["turns"] = int(r["cnt"])
            entry["latest_at"] = max(float(entry["latest_at"]), float(r["latest_at"] or 0.0))
        return sorted(
            merged.values(),
            key=lambda x: (x["latest_at"], x["turns"], x["memories"], x["scope_key"]),
            reverse=True,
        )

    def recent_stickers(self, scope_key: str, *, limit: int = 3) -> list[str]:
        """按最近的回复轮数计算冷却，期间没有发表情也应让旧图恢复可选。"""
        with self._connection(readonly=True) as db:
            rows = db.execute(
                """
                SELECT sticker FROM turns
                WHERE scope_key = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, max(0, limit)),
            ).fetchall()
        return [str(r["sticker"]) for r in rows if r["sticker"]]

    # ---------- 表情包库（FTS5 语境检索 + 启停 + 防复读） ----------

    def upsert_sticker(
        self,
        *,
        alias: str,
        file_name: str,
        fmt: str,
        tags: str = "",
        scene: str = "",
        description: str = "",
        is_exclusive: bool = True,
        enabled: bool = True,
        legacy_id: int | None = None,
        usage_count: int = 0,
    ) -> int:
        """幂等新增或更新一条表情包元数据并刷新 FTS5 索引。"""
        clean_alias = alias.strip()
        if not clean_alias:
            raise ValueError("表情包别名不能为空")
        toks = _tokenize_zh(f"{clean_alias} {tags} {scene} {description}")
        ts = time.time()
        with closing(self._connect()) as db, db:
            existing = db.execute("SELECT id,file_name,tags,scene,description FROM stickers WHERE alias = ?",
                                  (clean_alias,)).fetchone()
            if existing:
                sid = int(existing["id"])
                if tuple(existing)[1:] != (file_name, tags, scene, description):
                    db.execute("DELETE FROM sticker_vectors WHERE sticker_id = ?", (sid,))
                db.execute(
                    """
                    UPDATE stickers
                    SET legacy_id = COALESCE(?, legacy_id),
                        file_name = ?, fmt = ?, is_exclusive = ?,
                        tags = ?, scene = ?, description = ?, tokens = ?, enabled = ?
                    WHERE id = ?
                    """,
                    (legacy_id, file_name, fmt, int(is_exclusive), tags, scene, description, toks, int(enabled), sid),
                )
            else:
                cur = db.execute(
                    """
                    INSERT INTO stickers (
                        legacy_id, alias, file_name, fmt, is_exclusive,
                        tags, scene, description, tokens, enabled, usage_count, last_used_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        legacy_id,
                        clean_alias,
                        file_name,
                        fmt,
                        int(is_exclusive),
                        tags,
                        scene,
                        description,
                        toks,
                        int(enabled),
                        int(usage_count),
                        ts,
                    ),
                )
                sid = int(cur.lastrowid)
            db.execute("DELETE FROM stickers_fts WHERE sticker_id = ?", (sid,))
            db.execute("INSERT INTO stickers_fts (sticker_id, tokens) VALUES (?, ?)", (sid, toks))
            return sid

    def list_stickers(self, *, only_enabled: bool = False, q: str = "") -> list[StickerRecord]:
        """按别名/标签/场景查询表情包列表。"""
        with closing(self._connect()) as db:
            sql = "SELECT * FROM stickers"
            conds: list[str] = []
            params: list[object] = []
            if only_enabled:
                conds.append("enabled = 1")
            if q.strip():
                like = f"%{q.strip()}%"
                conds.append("(alias LIKE ? OR tags LIKE ? OR scene LIKE ? OR description LIKE ?)")
                params.extend([like, like, like, like])
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY is_exclusive DESC, usage_count DESC, id ASC"
            rows = db.execute(sql, params).fetchall()
        return [self._row_to_sticker(r) for r in rows]

    def get_sticker_by_alias(self, alias: str, *, only_enabled: bool = False) -> StickerRecord | None:
        with closing(self._connect()) as db:
            sql = "SELECT * FROM stickers WHERE alias = ?"
            if only_enabled:
                sql += " AND enabled = 1"
            row = db.execute(sql, (alias.strip(),)).fetchone()
        return self._row_to_sticker(row) if row else None

    def get_sticker_by_id(self, sid: int) -> StickerRecord | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM stickers WHERE id = ?", (sid,)).fetchone()
        return self._row_to_sticker(row) if row else None

    def update_sticker(
        self,
        sid: int,
        *,
        alias: str | None = None,
        tags: str | None = None,
        scene: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> StickerRecord | None:
        cur_rec = self.get_sticker_by_id(sid)
        if not cur_rec:
            return None
        new_alias = alias.strip() if isinstance(alias, str) and alias.strip() else cur_rec.alias
        new_tags = tags.strip() if isinstance(tags, str) else cur_rec.tags
        new_scene = scene.strip() if isinstance(scene, str) else cur_rec.scene
        new_desc = description.strip() if isinstance(description, str) else cur_rec.description
        new_enabled = cur_rec.enabled if enabled is None else bool(enabled)
        toks = _tokenize_zh(f"{new_alias} {new_tags} {new_scene} {new_desc}")
        with closing(self._connect()) as db, db:
            db.execute(
                """
                UPDATE stickers
                SET alias = ?, tags = ?, scene = ?, description = ?, tokens = ?, enabled = ?
                WHERE id = ?
                """,
                (new_alias, new_tags, new_scene, new_desc, toks, int(new_enabled), sid),
            )
            db.execute("DELETE FROM stickers_fts WHERE sticker_id = ?", (sid,))
            db.execute("INSERT INTO stickers_fts (sticker_id, tokens) VALUES (?, ?)", (sid, toks))
            if (new_alias, new_tags, new_scene, new_desc) != (
                    cur_rec.alias, cur_rec.tags, cur_rec.scene, cur_rec.description):
                db.execute("DELETE FROM sticker_vectors WHERE sticker_id = ?", (sid,))
        return self.get_sticker_by_id(sid)

    def delete_sticker(self, sid: int) -> StickerRecord | None:
        rec = self.get_sticker_by_id(sid)
        if not rec:
            return None
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM stickers_fts WHERE sticker_id = ?", (sid,))
            db.execute("DELETE FROM sticker_vectors WHERE sticker_id = ?", (sid,))
            db.execute("DELETE FROM stickers WHERE id = ?", (sid,))
        return rec

    def mark_sticker_used(self, alias: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE stickers SET usage_count = usage_count + 1, last_used_at = ? WHERE alias = ?",
                (time.time(), alias.strip()),
            )

    def select_candidate_stickers(
        self,
        query_text: str,
        *,
        recent_aliases: Iterable[str] = (),
        limit: int = 12,
    ) -> list[StickerRecord]:
        """结合当前语境 FTS5 召回与高频保底，并把近期发过的表情排到冷却区避免刷屏。"""
        recent_set = set(recent_aliases)
        terms = _extract_query_terms(query_text)
        picked: dict[int, StickerRecord] = {}

        with self._connection(readonly=True) as db:
            if terms:
                fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms[:24])
                try:
                    fts_rows = db.execute(
                        """
                        SELECT s.*
                        FROM stickers_fts f
                        JOIN stickers s ON s.id = f.sticker_id
                        WHERE s.enabled = 1 AND stickers_fts MATCH ?
                        ORDER BY bm25(stickers_fts), s.is_exclusive DESC, s.usage_count DESC
                        LIMIT ?
                        """,
                        (fts_query, max(limit, 8)),
                    ).fetchall()
                    for r in fts_rows:
                        rec = self._row_to_sticker(r)
                        picked[rec.id] = rec
                except sqlite3.OperationalError:
                    pass

            fallback_limit = max(limit + len(recent_set) + 4, 16)
            all_enabled = db.execute(
                """
                SELECT * FROM stickers
                WHERE enabled = 1
                ORDER BY is_exclusive DESC, usage_count DESC, id ASC
                LIMIT ?
                """,
                (fallback_limit,),
            ).fetchall()
            for r in all_enabled:
                rec = self._row_to_sticker(r)
                if len(picked) >= limit and rec.alias in recent_set:
                    continue
                picked.setdefault(rec.id, rec)
                if len(picked) >= limit + len(recent_set):
                    break

        fresh = [rec for rec in picked.values() if rec.alias not in recent_set]
        cooled = [rec for rec in picked.values() if rec.alias in recent_set]
        return (fresh + cooled)[:limit]

    def resolve_sticker(
        self,
        name_or_hint: str,
        *,
        recent_aliases: Iterable[str] = (),
    ) -> StickerRecord | None:
        """先按精确别名匹配启用表情，若模型输出情绪描述/近似名则走 FTS5 语义兜底。"""
        raw = name_or_hint.strip()
        if not raw:
            return None
        short = raw.split("（", 1)[0].split("(", 1)[0].strip()
        for alias in dict.fromkeys((raw, short)):
            exact = self.get_sticker_by_alias(alias)
            if exact:
                return exact if exact.enabled else None

        # 候选列表含热门保底图。近似名称至少要匹配真实标签或场景，
        # 否则「没有这个表情」也会被替换成库里最常用的第一张。
        terms = set(_extract_query_terms(raw)) - {"大肥", "肥鱼", "表情", "情包"}
        if not terms:
            return None
        recent = set(recent_aliases)
        for c in self.select_candidate_stickers(raw, recent_aliases=recent, limit=10):
            if c.alias in recent:
                continue
            # 动图名可能只是首帧（如「闭眼」实际会被雪球砸醒）。有标注时，
            # 模糊提示只按真实语义匹配；点名发送仍在上面的精确路径处理。
            words = _extract_query_terms(f"{c.tags} {c.scene}".strip() or c.alias)
            if terms.intersection(words):
                return c
        return None

    # ---------- 向量索引：L2 长期记忆 / L3 历史情景 / 多模态表情包 ----------

    @staticmethod
    def memory_embed_text(rec: MemoryRecord) -> str:
        return memory_document(rec.content, rec.trigger_tags or "")

    @staticmethod
    def sticker_embed_text(rec: StickerRecord) -> str:
        parts = [f"表情包名称：{rec.alias}"]
        if rec.tags:
            parts.append(f"情绪标签：{rec.tags}")
        if rec.scene:
            parts.append(f"适用场景：{rec.scene}")
        if rec.description:
            parts.append(f"描述：{rec.description}")
        return "；".join(parts)

    def cached_memory_vector(self, memory_id: int, *, model: str, dim: int, content_hash: str) -> array.array | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT vec FROM memory_vectors WHERE memory_id=? AND model=? AND dim=? AND content_hash=?",
                (memory_id, model, dim, content_hash),
            ).fetchone()
        return unpack_vector(row[0]) if row else None

    def upsert_memory_vector(
        self,
        memory_id: int,
        *,
        model: str,
        dim: int,
        content_hash: str,
        vec: array.array,
    ) -> None:
        ts = time.time()
        blob = pack_vector(vec)
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO memory_vectors (
                    memory_id, model, dim, content_hash, vec, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (int(memory_id), model, int(dim), content_hash, blob, ts),
            )

    def list_memories_missing_vector(
        self,
        *,
        model: str,
        dim: int,
        limit: int = 100,
        force: bool = False,
    ) -> list[MemoryRecord]:
        """列出缺失向量、模型/维度不一致或文本摘要过期的活跃记忆。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT m.*, v.model AS v_model, v.dim AS v_dim, v.content_hash AS v_hash
                FROM memories m
                LEFT JOIN memory_vectors v ON v.memory_id = m.id
                WHERE m.status = 'active'
                ORDER BY m.id DESC
                """
            ).fetchall()
        missing: list[MemoryRecord] = []
        for r in rows:
            rec = self._row_to_memory(r)
            cur_hash = content_sha1(self.memory_embed_text(rec))
            if (
                force
                or r["v_model"] != model
                or int(r["v_dim"] or 0) != int(dim)
                or r["v_hash"] != cur_hash
            ):
                missing.append(rec)
                if len(missing) >= limit:
                    break
        return missing

    def find_similar_active_memory(
        self,
        scope_key: str,
        query_vec: array.array,
        *,
        model: str,
        dim: int,
        min_score: float = 0.88,
        exclude_ids: Iterable[int] = (),
    ) -> tuple[MemoryRecord, float] | None:
        """在指定作用域内查找与目标向量语义高度重复的活跃记忆。"""
        if not query_vec:
            return None
        exclude_set = set(exclude_ids)
        best_rec: MemoryRecord | None = None
        best_score = float(min_score)
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT m.*, v.vec AS v_vec
                FROM memories m
                JOIN memory_vectors v ON v.memory_id = m.id
                WHERE m.scope_key = ? AND m.status = 'active'
                  AND v.model = ? AND v.dim = ?
                """,
                (scope_key, model, int(dim)),
            )
            for r in rows:
                mid = int(r["id"])
                if mid in exclude_set:
                    continue
                vec = unpack_vector(r["v_vec"])
                score = cosine_dot(query_vec, vec)
                if score >= best_score:
                    best_score = score
                    best_rec = self._row_to_memory(r)
        if best_rec is None:
            return None
        return best_rec, best_score

    def find_conflict_candidate_memory(
        self,
        scope_key: str,
        query_vec: array.array,
        *,
        model: str,
        dim: int,
        subject: str = "",
        min_score: float = 0.78,
        exclude_ids: Iterable[int] = (),
    ) -> tuple[MemoryRecord, float] | None:
        """查找可能被新事实覆写的非置顶、未锁定同主体相似记忆（绝不触碰 pinned/tier_locked）。"""
        if not query_vec:
            return None
        exclude_set = set(exclude_ids)
        norm_subj = (subject or "").strip().casefold()
        best_rec: MemoryRecord | None = None
        best_score = float(min_score)
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT m.*, v.vec AS v_vec
                FROM memories m
                JOIN memory_vectors v ON v.memory_id = m.id
                WHERE m.scope_key = ? AND m.status = 'active'
                  AND m.pinned = 0 AND m.tier_locked = 0
                  AND m.category != 'entity_dossier'
                  AND v.model = ? AND v.dim = ?
                """,
                (scope_key, model, int(dim)),
            )
            for r in rows:
                mid = int(r["id"])
                if mid in exclude_set:
                    continue
                rec_subj = str(r["subject"] or "").strip().casefold()
                if norm_subj and rec_subj and rec_subj != norm_subj:
                    continue
                vec = unpack_vector(r["v_vec"])
                score = cosine_dot(query_vec, vec)
                if score >= best_score:
                    best_score = score
                    best_rec = self._row_to_memory(r)
        if best_rec is None:
            return None
        return best_rec, best_score

    def list_subject_groups_for_dossier(
        self,
        scope_key: str,
        *,
        min_items: int = 4,
        min_chars: int = 160,
        max_per_group: int = 12,
    ) -> list[tuple[str, list[MemoryRecord]]]:
        """按非空 subject 聚合同作用域非置顶、未锁定活跃记忆，返回达到实体档案卡蒸馏阈值的分组。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_key = ? AND status = 'active'
                  AND pinned = 0 AND tier_locked = 0 AND expires_at = 0
                  AND TRIM(COALESCE(subject, '')) != ''
                ORDER BY
                  CASE WHEN category = 'entity_dossier' THEN 0 ELSE 1 END,
                  importance DESC, updated_at DESC, id DESC
                """,
                (scope_key,),
            ).fetchall()
        grouped: dict[str, list[MemoryRecord]] = {}
        display_name: dict[str, str] = {}
        for r in rows:
            rec = self._row_to_memory(r)
            key = rec.subject.strip().casefold()
            if not key or key in {"大肥鱼", "本鱼"}:
                continue
            display_name.setdefault(key, rec.subject.strip())
            grouped.setdefault(key, []).append(rec)

        result: list[tuple[str, list[MemoryRecord]]] = []
        for key, items in grouped.items():
            non_dossier = [m for m in items if m.category != "entity_dossier"]
            if len(non_dossier) < max(3, int(min_items)):
                continue
            total_chars = sum(len(m.content) for m in non_dossier)
            if total_chars < max(80, int(min_chars)):
                continue
            # 若已有旧实体卡，一并带入本次增量融合，最多处理 max_per_group 条
            result.append((display_name[key], items[:max_per_group]))
        result.sort(key=lambda pair: (-len(pair[1]), -sum(len(m.content) for m in pair[1])))
        return result

    @staticmethod
    def _sync_memory_graph_edges(
        db: sqlite3.Connection,
        memory_id: int,
        scope_key: str,
        content: str,
        *,
        subject: str = "",
        trigger_tags: str = "",
    ) -> int:
        """在事务内同步单条活跃记忆的海马体实体图谱边。"""
        mid = int(memory_id)
        db.execute("DELETE FROM memory_graph_edges WHERE memory_id = ?", (mid,))
        nodes = extract_entity_nodes(content, subject=subject, trigger_tags=trigger_tags)
        if not nodes:
            return 0
        db.executemany(
            "INSERT OR REPLACE INTO memory_graph_edges (memory_id, scope_key, entity, weight) VALUES (?, ?, ?, ?)",
            [(mid, scope_key, ent, w) for ent, w in nodes],
        )
        return len(nodes)

    def backfill_memory_graph(self, *, limit: int = 2000) -> int:
        """幂等回填存量活跃记忆的海马体图谱边（毫秒级纯本地执行，老库零感知升级）。"""
        with closing(self._connect()) as db, db:
            rows = db.execute(
                """
                SELECT m.id, m.scope_key, m.content, m.subject, m.trigger_tags
                FROM memories m
                WHERE m.status = 'active'
                  AND NOT EXISTS (
                      SELECT 1 FROM memory_graph_edges g WHERE g.memory_id = m.id
                  )
                ORDER BY m.id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            rebuilt = 0
            for r in rows:
                if self._sync_memory_graph_edges(
                    db,
                    int(r["id"]),
                    str(r["scope_key"]),
                    str(r["content"] or ""),
                    subject=str(r["subject"] or ""),
                    trigger_tags=str(r["trigger_tags"] or ""),
                ):
                    rebuilt += 1
            return rebuilt

    def get_memory_graph_stats(self, scope_key: str, *, top_entities: int = 12) -> dict:
        """返回当前作用域海马体图谱规模、高频关联实体节点与已蒸馏实体档案卡概览。"""
        with closing(self._connect()) as db:
            cnt_row = db.execute(
                """
                SELECT COUNT(*) AS edges_cnt,
                       COUNT(DISTINCT g.memory_id) AS mems_cnt,
                       COUNT(DISTINCT g.entity) AS ents_cnt
                FROM memory_graph_edges g
                JOIN memories m ON m.id = g.memory_id
                WHERE g.scope_key = ? AND m.scope_key = ? AND m.status = 'active'
                """,
                (scope_key, scope_key),
            ).fetchone()
            top_rows = db.execute(
                """
                SELECT g.entity, COUNT(DISTINCT g.memory_id) AS mem_cnt
                FROM memory_graph_edges g
                JOIN memories m ON m.id = g.memory_id
                WHERE g.scope_key = ? AND m.scope_key = ? AND m.status = 'active'
                GROUP BY g.entity
                ORDER BY mem_cnt DESC, g.entity ASC
                LIMIT ?
                """,
                (scope_key, scope_key, max(1, int(top_entities))),
            ).fetchall()
            dossier_rows = db.execute(
                """
                SELECT id, subject, content, trigger_tags, updated_at
                FROM memories
                WHERE scope_key = ? AND status = 'active' AND category = 'entity_dossier'
                ORDER BY updated_at DESC, id DESC
                LIMIT 12
                """,
                (scope_key,),
            ).fetchall()
        return {
            "edges_count": int(cnt_row["edges_cnt"] or 0) if cnt_row else 0,
            "indexed_memories": int(cnt_row["mems_cnt"] or 0) if cnt_row else 0,
            "unique_entities": int(cnt_row["ents_cnt"] or 0) if cnt_row else 0,
            "dossiers_count": len(dossier_rows),
            "top_entities": [
                {"entity": str(r["entity"]), "count": int(r["mem_cnt"] or 0)}
                for r in top_rows
            ],
            "dossiers": [
                {
                    "id": int(r["id"]),
                    "subject": str(r["subject"] or ""),
                    "content": str(r["content"] or ""),
                    "trigger_tags": str(r["trigger_tags"] or ""),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in dossier_rows
            ],
        }

    def graph_expand_memories(
        self,
        scope_key: str,
        query_text: str,
        *,
        seed_memory_ids: Sequence[int] = (),
        exclude_ids: Iterable[int] = (),
        limit: int = 12,
        deadline: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """基于 SQLite memory_graph_edges 索引执行有界 1~2 跳海马体多跳联想，避免每轮全表扫描整张边表。"""
        if (cancel_check and cancel_check()) or (deadline is not None and time.monotonic() >= deadline):
            return []
        q_ents = extract_query_entities(query_text)
        seeds = [int(x) for x in seed_memory_ids if int(x) > 0][:8]
        if not q_ents and not seeds:
            return []
        now_ts = time.time()
        edge_set: dict[tuple[int, str], float] = {}
        fetched_entities: set[str] = set()
        hop1_mids: list[int] = []
        with self._connection(readonly=True) as db:
            # 1) 索引一跳：仅拉取命中查询实体的边（走 idx_memory_graph_scope_entity）
            if q_ents:
                q_ph = ",".join("?" for _ in q_ents)
                rows_h1 = db.execute(
                    f"""
                    SELECT g.memory_id, g.entity, g.weight
                    FROM memory_graph_edges g
                    JOIN memories m ON m.id = g.memory_id
                    WHERE g.scope_key = ? AND g.entity IN ({q_ph})
                      AND m.scope_key = ? AND m.status = 'active'
                      AND (m.expires_at <= 0 OR m.expires_at > ?)
                    ORDER BY g.weight DESC, g.memory_id DESC
                    LIMIT 400
                    """,
                    (scope_key, *q_ents, scope_key, now_ts),
                ).fetchall()
                fetched_entities.update(q_ents)
                for r in rows_h1:
                    mid = int(r["memory_id"])
                    ent = str(r["entity"])
                    w = float(r["weight"])
                    edge_set[(mid, ent)] = max(edge_set.get((mid, ent), 0.0), w)
                    if mid not in hop1_mids and len(hop1_mids) < 16:
                        hop1_mids.append(mid)

            if (cancel_check and cancel_check()) or (deadline is not None and time.monotonic() >= deadline):
                return []

            # 2) 拉取种子记忆（向量/FTS 种子 + 一跳命中记忆）所关联的实体（走主键 memory_id）
            seed_pool = list(dict.fromkeys([*seeds, *hop1_mids]))[:16]
            hop2_entities: list[str] = []
            if seed_pool:
                m_ph = ",".join("?" for _ in seed_pool)
                rows_seed = db.execute(
                    f"""
                    SELECT g.memory_id, g.entity, g.weight
                    FROM memory_graph_edges g
                    JOIN memories m ON m.id = g.memory_id
                    WHERE g.scope_key = ? AND g.memory_id IN ({m_ph})
                      AND m.scope_key = ? AND m.status = 'active'
                      AND (m.expires_at <= 0 OR m.expires_at > ?)
                    """,
                    (scope_key, *seed_pool, scope_key, now_ts),
                ).fetchall()
                for r in rows_seed:
                    mid = int(r["memory_id"])
                    ent = str(r["entity"])
                    w = float(r["weight"])
                    edge_set[(mid, ent)] = max(edge_set.get((mid, ent), 0.0), w)
                    if ent not in fetched_entities and ent not in hop2_entities and len(hop2_entities) < 24:
                        hop2_entities.append(ent)

            if (cancel_check and cancel_check()) or (deadline is not None and time.monotonic() >= deadline):
                return []

            # 3) 索引二跳：仅拉取共享实体扩展出的相邻记忆边
            if hop2_entities:
                e_ph = ",".join("?" for _ in hop2_entities)
                rows_h2 = db.execute(
                    f"""
                    SELECT g.memory_id, g.entity, g.weight
                    FROM memory_graph_edges g
                    JOIN memories m ON m.id = g.memory_id
                    WHERE g.scope_key = ? AND g.entity IN ({e_ph})
                      AND m.scope_key = ? AND m.status = 'active'
                      AND (m.expires_at <= 0 OR m.expires_at > ?)
                    ORDER BY g.weight DESC, g.memory_id DESC
                    LIMIT 600
                    """,
                    (scope_key, *hop2_entities, scope_key, now_ts),
                ).fetchall()
                for r in rows_h2:
                    mid = int(r["memory_id"])
                    ent = str(r["entity"])
                    w = float(r["weight"])
                    edge_set[(mid, ent)] = max(edge_set.get((mid, ent), 0.0), w)

            if not edge_set:
                return []
            ranked = expand_graph_ppr(
                query_entities=q_ents,
                seed_memory_ids=seeds,
                edges=((mid, ent, w) for (mid, ent), w in edge_set.items()),
                exclude_ids=exclude_ids,
                max_results=max(1, int(limit)),
            )
            if not ranked:
                return []
            ids = [mid for mid, _sc in ranked]
            placeholders = ",".join("?" for _ in ids)
            rec_map = {
                int(row["id"]): self._row_to_memory(row)
                for row in db.execute(
                    f"""SELECT * FROM memories WHERE scope_key=? AND status='active'
                        AND (expires_at <= 0 OR expires_at > ?) AND id IN ({placeholders})""",
                    (scope_key, now_ts, *ids),
                )
            }
            return [(rec_map[mid], sc) for mid, sc in ranked if mid in rec_map]

    def prefetch_memory_ids(self, scope_key: str, cues: str, *, exclude_ids: Iterable[int],
                            limit: int = 24) -> tuple[int, ...]:
        """向量请求在途时完成 FTS 排序。只交付候选编号，稍后重新检查有效性。"""
        return tuple(m.id for m in self.search_memories_for_draft(
            scope_key, cues, exclude_ids=exclude_ids, limit=limit,
        ))

    def resolve_live_memory_ids(
        self,
        scope_key: str,
        ids: Sequence[int],
        *,
        exclude_ids: Iterable[int] = (),
    ) -> list[MemoryRecord]:
        """按主键批量复核预取候选编号的实时有效性（同作用域、active 且未过期），绝不复活已归档或跨会话条目。"""
        if not ids:
            return []
        with self._connection(readonly=True) as db:
            return self._live_candidates(db, scope_key, ids, set(exclude_ids))

    @staticmethod
    def _live_candidates(db: sqlite3.Connection, scope_key: str, ids: Sequence[int],
                         excluded: set[int]) -> list[MemoryRecord]:
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = db.execute(
            f"""SELECT * FROM memories WHERE scope_key = ? AND status = 'active'
                AND id IN ({placeholders}) AND (expires_at <= 0 OR expires_at > ?)""",
            (scope_key, *ids, time.time()),
        )
        by_id = {r["id"]: LiteStore._row_to_memory(r) for r in rows if r["id"] not in excluded}
        return [by_id[mid] for mid in ids if mid in by_id]

    def hybrid_search_memories(
        self,
        scope_key: str,
        query_text: str,
        query_vec: array.array | None,
        *,
        model: str,
        dim: int,
        limit: int = 24,
        exclude_ids: Iterable[int] = (),
        min_vec_score: float = 0.48,
        include_fallback: bool = True,
        sender_label: str = "",
        is_owner: bool = False,
        prefetched_ids: tuple[int, ...] | None = None,
        deadline: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
        max_vector_scan: int = 800,
    ) -> tuple[list[MemoryRecord], dict[int, float]]:
        """三路 RRF 融合：向量语义检索 + FTS5 字面检索 + SQLite 海马体 2 跳图谱联想 + 重要度/说话人加权。"""
        def _timed_out() -> bool:
            return bool((cancel_check and cancel_check()) or (deadline is not None and time.monotonic() >= deadline))

        exclude_set = set(exclude_ids)
        if not query_vec:
            if include_fallback:
                base_recs = self.search_memories(scope_key, query_text, limit=limit, exclude_ids=exclude_set)
            elif prefetched_ids is not None:
                with self._connection(readonly=True) as db:
                    base_recs = self._live_candidates(db, scope_key, prefetched_ids[:limit], exclude_set)
            else:
                base_recs = self.search_memories_for_draft(scope_key, query_text, exclude_ids=exclude_set, limit=limit)
            if not query_text.strip() or _timed_out():
                return base_recs, {}
            # 无向量降级路径也启用本地 2 跳海马体图谱扩展（补齐多跳隐式关联，零网络耗时）
            seed_ids = [m.id for m in base_recs[:6]]
            graph_hits = self.graph_expand_memories(
                scope_key,
                query_text,
                seed_memory_ids=seed_ids,
                exclude_ids=exclude_set,
                limit=max(6, limit // 2),
                deadline=deadline,
                cancel_check=cancel_check,
            )
            if not graph_hits:
                return base_recs, {}
            merged: list[MemoryRecord] = list(base_recs)
            seen = {m.id for m in merged}
            for rec, _sc in graph_hits:
                if rec.id not in seen:
                    merged.append(rec)
                    seen.add(rec.id)
            return merged[:limit], {}

        records_by_id: dict[int, MemoryRecord] = {}
        vec_scores: dict[int, float] = {}
        fts_ranked: list[int] = []
        vec_ranked: list[int] = []
        learned_fallback: list[int] = []
        now_ts = time.time()

        with self._connection(readonly=True) as db:
            # 1) 有界作用域活跃记忆向量粗排（走 idx_memories_scope_tier，避免超大库全表扫描）
            v_rows = db.execute(
                """
                SELECT m.id, v.vec AS v_vec
                FROM memories m
                JOIN memory_vectors v ON v.memory_id = m.id
                WHERE m.scope_key = ? AND m.status = 'active'
                  AND (m.expires_at <= 0 OR m.expires_at > ?) AND v.model = ? AND v.dim = ?
                ORDER BY m.tier ASC, m.importance DESC, m.updated_at DESC, m.id DESC
                LIMIT ?
                """,
                (scope_key, now_ts, model, int(dim), max(50, int(max_vector_scan))),
            )
            for idx_row, r in enumerate(v_rows):
                if idx_row & 63 == 0 and _timed_out():
                    break
                mid = int(r["id"])
                if mid in exclude_set:
                    continue
                sim = cosine_dot(query_vec, unpack_vector(r["v_vec"]))
                if sim >= min_vec_score:
                    vec_scores[mid] = sim
            candidates = heapq.nlargest(20, vec_scores, key=lambda mid: (vec_scores[mid], mid))
            if candidates:
                ids = ",".join("?" for _ in candidates)
                for row in db.execute(
                    f"""SELECT * FROM memories WHERE scope_key=? AND status='active'
                        AND (expires_at <= 0 OR expires_at > ?) AND id IN ({ids})""",
                    (scope_key, now_ts, *candidates),
                ):
                    records_by_id[row["id"]] = self._row_to_memory(row)
                vec_ranked = [mid for mid in candidates if mid in records_by_id]

            # 空元组也表示检索已结束，不能因为零命中再查一次。
            if prefetched_ids is None:
                lexical = self._lexical_candidates(db, scope_key, query_text, exclude_set, 12)
            else:
                lexical = self._live_candidates(db, scope_key, prefetched_ids, exclude_set)[:12]
            for rec in lexical:
                records_by_id.setdefault(rec.id, rec)
                fts_ranked.append(rec.id)

            # 3) 可选：最新 3 条 learned/manual 保底（防止刚教的新梗短问句漏召回）
            if include_fallback and not _timed_out():
                l_rows = db.execute(
                    """
                    SELECT * FROM memories
                    WHERE scope_key = ? AND status = 'active' AND source IN ('learned', 'manual')
                      AND (expires_at <= 0 OR expires_at > ?)
                    ORDER BY updated_at DESC, id DESC
                    LIMIT ?
                    """,
                    (scope_key, now_ts, 3 + len(exclude_set)),
                ).fetchall()
                for r in l_rows:
                    mid = int(r["id"])
                    if mid in exclude_set:
                        continue
                    records_by_id.setdefault(mid, self._row_to_memory(r))
                    learned_fallback.append(mid)
                    if len(learned_fallback) >= 3:
                        break

        # 3.5) 海马体 2 跳图谱联想（从向量与 FTS 种子顺藤摸瓜补齐多跳隐藏关联记忆）
        graph_ranked: list[int] = []
        if (query_text.strip() or vec_ranked or fts_ranked) and not _timed_out():
            seed_for_graph = list(dict.fromkeys([*vec_ranked[:4], *fts_ranked[:4]]))
            for rec, _gsc in self.graph_expand_memories(
                scope_key,
                query_text,
                seed_memory_ids=seed_for_graph,
                exclude_ids=exclude_set,
                limit=10,
                deadline=deadline,
                cancel_check=cancel_check,
            ):
                records_by_id.setdefault(rec.id, rec)
                graph_ranked.append(rec.id)

        # 4) 三路 RRF 融合（向量 + FTS5 + 海马体图谱）+ 重要度/说话人匹配加权 + Sonnet 半衰期衰减
        rrf_k = 60.0
        fused: dict[int, float] = {}
        for rank, mid in enumerate(vec_ranked):
            fused[mid] = fused.get(mid, 0.0) + 1.0 / (rrf_k + rank + 1.0)
        for rank, mid in enumerate(fts_ranked):
            fused[mid] = fused.get(mid, 0.0) + 1.0 / (rrf_k + rank + 1.0)
        for rank, mid in enumerate(graph_ranked):
            fused[mid] = fused.get(mid, 0.0) + 0.72 / (rrf_k + rank + 1.0)
        for mid in learned_fallback:
            fused[mid] = fused.get(mid, 0.0) + 0.005

        speaker_tokens: set[str] = set()
        clean_sender = (sender_label or "").strip()
        if clean_sender:
            speaker_tokens.add(clean_sender)
            base_sender = clean_sender.split("（", 1)[0].split("(", 1)[0].strip()
            if len(base_sender) >= 2:
                speaker_tokens.add(base_sender)
        if is_owner:
            speaker_tokens.add("主人")

        for mid in list(fused):
            rec = records_by_id[mid]
            last_touch = max(float(rec.updated_at or 0.0), float(rec.last_recalled_at or 0.0), float(rec.created_at or 0.0))
            age_days = max(0.0, (now_ts - last_touch) / 86400.0)
            imp_bonus = (max(1, min(10, int(rec.importance))) / 10.0) * 0.005
            recency_bonus = 0.002 / (1.0 + age_days / 30.0)
            speaker_bonus = 0.0
            if speaker_tokens:
                subj = (rec.subject or "").strip()
                if (subj and any(tok in subj or subj in tok for tok in speaker_tokens)) or any(
                    rec.content.startswith(tok) for tok in speaker_tokens
                ):
                    speaker_bonus = 0.008
            score = fused[mid] + imp_bonus + recency_bonus + speaker_bonus
            # Sonnet 细节层应用温和 35 天半衰期衰减（未常被回忆的老细节自然退后）
            if rec.tier == TIER_SONNET and age_days > 7.0:
                decay = 0.5 ** ((age_days - 7.0) / 35.0)
                score *= (0.45 + 0.55 * decay)
            fused[mid] = score

        ordered_ids = sorted(
            fused.keys(),
            key=lambda mid: (-fused[mid], -vec_scores.get(mid, 0.0), -mid),
        )
        return [records_by_id[mid] for mid in ordered_ids[:limit]], vec_scores

    def hybrid_search_memories_for_draft(
        self,
        scope_key: str,
        draft_text: str,
        draft_vec: array.array | None,
        *,
        model: str,
        dim: int,
        exclude_ids: Iterable[int] = (),
        limit: int = 6,
        min_vec_score: float = 0.58,
    ) -> list[MemoryRecord]:
        """无保底草稿反查：结合向量高阈值与 FTS5 探测主轮漏召回记忆。"""
        if draft_vec is None or not draft_vec:
            return self.search_memories_for_draft(
                scope_key, draft_text, exclude_ids=exclude_ids, limit=limit
            )
        recalled, _ = self.hybrid_search_memories(
            scope_key,
            draft_text,
            draft_vec,
            model=model,
            dim=dim,
            limit=limit,
            exclude_ids=exclude_ids,
            min_vec_score=min_vec_score,
            include_fallback=False,
        )
        return recalled

    def oldest_recent_turn_id(self, scope_key: str, *, limit: int = 12) -> int | None:
        """返回指定作用域最近 limit 轮中最早一条的 turns.id，用于排除 L3 重叠切片。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id FROM turns WHERE scope_key = ? ORDER BY id DESC LIMIT ?",
                (scope_key, max(1, int(limit))),
            ).fetchall()
        if not rows:
            return None
        return int(rows[-1]["id"])

    def sync_turn_episodes(
        self,
        scope_key: str,
        *,
        topic_gap_sec: int = 900,
        max_turns: int = 8,
        max_chars: int = 900,
        overlap_turns: int = 2,
        min_turns: int = 2,
        min_chars: int = 25,
        exclude_recent_turns: int = 12,
    ) -> int:
        """只从上次最后一段的起点向后切片。保留已向量化的历史，并在隐私边界处断开。"""
        max_turns = max(1, max_turns)
        safe_overlap = max(0, min(overlap_turns, max_turns - 1))
        now_ts = time.time()
        with closing(self._connect()) as db, db:
            tail = db.execute(
                "SELECT id FROM turns WHERE scope_key=? ORDER BY id DESC LIMIT 1 OFFSET ?",
                (scope_key, max(0, exclude_recent_turns)),
            ).fetchone()
            if not tail:
                return 0
            last = db.execute(
                "SELECT start_turn_id,end_turn_id FROM turn_episodes WHERE scope_key=? AND end_turn_id<=? "
                "ORDER BY end_turn_id DESC LIMIT 1", (scope_key, tail[0]),
            ).fetchone()
            if last and last["end_turn_id"] == tail[0]:
                return 0
            start = last["start_turn_id"] if last else 0
            covered = last["end_turn_id"] if last else 0
            cursor = db.execute(
                "SELECT id,role,sender_id,sender_label,content,image_note,created_at,exclude_recall "
                "FROM turns WHERE scope_key=? AND id>=? AND id<=? ORDER BY id",
                (scope_key, start, tail[0]),
            )
            # 只保留一个小窗口，避免长历史在内存里同时展开成原始记录、分组和文本三份。
            chunk: list[tuple[sqlite3.Row, str]] = []

            def emit() -> int:
                if not chunk or len(chunk) < min_turns or chunk[-1][0]["id"] <= covered:
                    return 0
                if sum(len(r["content"].strip()) for r, _ in chunk) < min_chars:
                    return 0
                first, final = chunk[0][0], chunk[-1][0]
                body = "\n".join(line for _, line in chunk)
                result = db.execute(
                    """INSERT OR IGNORE INTO turn_episodes(
                        scope_key, start_turn_id, end_turn_id, started_at, ended_at,
                        turn_count, content, content_hash, model, dim, vec, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 0, NULL, ?)""",
                    (scope_key, first["id"], final["id"], first["created_at"], final["created_at"],
                     len(chunk), body, content_sha1(body), now_ts),
                )
                if result.rowcount and covered and first["id"] == start:
                    # 新消息只延长了尚未切完的尾段。原来的短前缀已被完整覆盖，保留它会让
                    # 逐轮补算产生近六倍重复情景，也会让同一件事反复占据召回位。
                    db.execute(
                        "DELETE FROM turn_episodes WHERE scope_key=? AND start_turn_id=? AND end_turn_id<?",
                        (scope_key, start, final["id"]),
                    )
                return result.rowcount

            inserted, size = 0, 0
            for row in cursor:
                skip = row["exclude_recall"] or row["sender_id"] == "webui_owner" or not safe_detail(row["content"])
                if skip or (chunk and row["created_at"] - chunk[-1][0]["created_at"] >= topic_gap_sec):
                    inserted += emit()
                    chunk.clear()
                    size = 0
                if skip:
                    continue
                who = "大肥鱼" if row["role"] == "assistant" else (row["sender_label"].strip() or "群友")
                extra = f" [{row['image_note']}]" if row["image_note"] else ""
                body = row["content"].strip().replace("\n", " ")
                line = f"{who}: {body}{extra}"
                while chunk and (len(chunk) >= max_turns or size + len(line) > max_chars):
                    inserted += emit()
                    del chunk[:max(1, len(chunk) - safe_overlap)]
                    size = sum(len(part) for _, part in chunk)
                chunk.append((row, line))
                size += len(line)
            return inserted + emit()


    def list_episodes_missing_vector(
        self,
        *,
        model: str,
        dim: int,
        limit: int = 100,
        force: bool = False,
    ) -> list[EpisodeRecord]:
        with closing(self._connect()) as db:
            if force:
                rows = db.execute(
                    "SELECT * FROM turn_episodes ORDER BY end_turn_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT * FROM turn_episodes
                    WHERE vec IS NULL OR model != ? OR dim != ?
                    ORDER BY end_turn_id DESC
                    LIMIT ?
                    """,
                    (model, int(dim), limit),
                ).fetchall()
        return [
            EpisodeRecord(
                id=int(r["id"]),
                scope_key=str(r["scope_key"]),
                start_turn_id=int(r["start_turn_id"]),
                end_turn_id=int(r["end_turn_id"]),
                started_at=float(r["started_at"]),
                ended_at=float(r["ended_at"]),
                turn_count=int(r["turn_count"]),
                content=str(r["content"]),
            )
            for r in rows
        ]

    def upsert_episode_vector(
        self,
        episode_id: int,
        *,
        model: str,
        dim: int,
        vec: array.array,
    ) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                UPDATE turn_episodes
                SET model = ?, dim = ?, vec = ?, updated_at = ?
                WHERE id = ?
                """,
                (model, int(dim), pack_vector(vec), time.time(), int(episode_id)),
            )

    def search_turn_episodes(
        self,
        scope_key: str,
        query_vec: array.array | None,
        *,
        model: str,
        dim: int,
        exclude_after_turn_id: int | None = None,
        min_score: float = 0.65,
        limit: int = 2,
        deadline: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
        max_scan: int = 400,
    ) -> list[EpisodeRecord]:
        """严格按 scope_key 有界召回高相似历史情景切片，并排除近期对话边界防止重复。"""
        if not query_vec or limit <= 0:
            return []
        if (cancel_check and cancel_check()) or (deadline is not None and time.monotonic() >= deadline):
            return []
        sql = (
            "SELECT id,start_turn_id,end_turn_id,vec FROM turn_episodes "
            "WHERE scope_key = ? AND vec IS NOT NULL AND model = ? AND dim = ?"
        )
        params: list[object] = [scope_key, model, int(dim)]
        if exclude_after_turn_id is not None:
            sql += " AND end_turn_id < ?"
            params.append(int(exclude_after_turn_id))
        sql += " ORDER BY end_turn_id DESC LIMIT ?"
        params.append(max(20, int(max_scan)))
        with self._connection(readonly=True) as db:
            rows = db.execute(sql, params)
            # 粗排只保留分数和区间。命中很多相似对话时也不在内存里复制所有历史正文。
            hits: list[tuple[float, int, int, int]] = []
            for idx_row, r in enumerate(rows):
                if idx_row & 63 == 0 and (
                    (cancel_check and cancel_check())
                    or (deadline is not None and time.monotonic() >= deadline)
                ):
                    break
                sim = cosine_dot(query_vec, unpack_vector(r["vec"]))
                if sim >= min_score:
                    hits.append((sim, r["end_turn_id"], r["start_turn_id"], r["id"]))
            hits.sort(reverse=True)
            picked: list[EpisodeRecord] = []
            for score, end, start, eid in hits:
                if any(start <= ep.end_turn_id and end >= ep.start_turn_id for ep in picked):
                    continue
                row = db.execute(
                    "SELECT started_at,ended_at,turn_count,content FROM turn_episodes WHERE id=? AND scope_key=?",
                    (eid, scope_key),
                ).fetchone()
                if not row:
                    continue
                picked.append(EpisodeRecord(eid, scope_key, start, end, row["started_at"], row["ended_at"],
                                            row["turn_count"], row["content"], score=score))
                if len(picked) >= limit:
                    break
        return picked

    def upsert_sticker_vector(
        self,
        sticker_id: int,
        *,
        model: str,
        dim: int,
        content_hash: str,
        has_image: bool,
        vec: array.array,
    ) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO sticker_vectors (
                    sticker_id, model, dim, content_hash, has_image, vec, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(sticker_id), model, int(dim), content_hash, int(bool(has_image)), pack_vector(vec), time.time()),
            )

    def list_stickers_missing_vector(
        self,
        *,
        model: str,
        dim: int,
        limit: int = 100,
        force: bool = False,
    ) -> list[StickerRecord]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT s.*, v.model AS v_model, v.dim AS v_dim, v.content_hash AS v_hash
                FROM stickers s
                LEFT JOIN sticker_vectors v ON v.sticker_id = s.id
                WHERE s.enabled = 1
                ORDER BY s.is_exclusive DESC, s.usage_count DESC, s.id ASC
                """
            ).fetchall()
        missing: list[StickerRecord] = []
        for r in rows:
            rec = self._row_to_sticker(r)
            cur_hash = content_sha1(f"{rec.file_name}|{self.sticker_embed_text(rec)}")
            if (
                force
                or r["v_model"] != model
                or int(r["v_dim"] or 0) != int(dim)
                or r["v_hash"] != cur_hash
            ):
                missing.append(rec)
                if len(missing) >= limit:
                    break
        return missing

    def select_candidate_stickers_hybrid(
        self,
        query_text: str,
        query_vec: array.array | None,
        *,
        model: str,
        dim: int,
        recent_aliases: Iterable[str] = (),
        limit: int = 12,
    ) -> list[StickerRecord]:
        """多模态向量 + FTS5 融合筛选表情包候选，并保持近期防复读冷却排序。"""
        if query_vec is None or not query_vec:
            return self.select_candidate_stickers(query_text, recent_aliases=recent_aliases, limit=limit)

        recent_set = set(recent_aliases)
        by_id: dict[int, StickerRecord] = {}
        vec_ranked: list[int] = []
        fts_ranked: list[int] = []

        with self._connection(readonly=True) as db:
            v_rows = db.execute(
                """
                SELECT s.*, v.vec AS v_vec
                FROM stickers s
                JOIN sticker_vectors v ON v.sticker_id = s.id
                WHERE s.enabled = 1 AND v.model = ? AND v.dim = ?
                """,
                (model, int(dim)),
            ).fetchall()
            scored: list[tuple[float, int]] = []
            for r in v_rows:
                rec = self._row_to_sticker(r)
                by_id[rec.id] = rec
                scored.append((cosine_dot(query_vec, unpack_vector(r["v_vec"])), rec.id))
            scored.sort(key=lambda pair: (-pair[0], -pair[1]))
            vec_ranked = [sid for _, sid in scored[: max(limit, 16)]]

            terms = _extract_query_terms(query_text)
            if terms:
                fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms[:24])
                try:
                    fts_rows = db.execute(
                        """
                        SELECT s.*
                        FROM stickers_fts f
                        JOIN stickers s ON s.id = f.sticker_id
                        WHERE s.enabled = 1 AND stickers_fts MATCH ?
                        ORDER BY bm25(stickers_fts), s.is_exclusive DESC, s.usage_count DESC
                        LIMIT ?
                        """,
                        (fts_query, max(limit, 12)),
                    ).fetchall()
                    for r in fts_rows:
                        rec = self._row_to_sticker(r)
                        by_id.setdefault(rec.id, rec)
                        if rec.id not in fts_ranked:
                            fts_ranked.append(rec.id)
                except sqlite3.OperationalError:
                    pass

            if len(by_id) < limit + len(recent_set):
                all_enabled = db.execute(
                    """
                    SELECT * FROM stickers
                    WHERE enabled = 1
                    ORDER BY is_exclusive DESC, usage_count DESC, id ASC
                    LIMIT ?
                    """,
                    (max(limit + len(recent_set) + 4, 16),),
                ).fetchall()
                for r in all_enabled:
                    rec = self._row_to_sticker(r)
                    by_id.setdefault(rec.id, rec)

        if not vec_ranked:
            return self.select_candidate_stickers(query_text, recent_aliases=recent_aliases, limit=limit)

        rrf_k = 30.0
        fused: dict[int, float] = {}
        for rank, sid in enumerate(vec_ranked):
            fused[sid] = fused.get(sid, 0.0) + 1.2 / (rrf_k + rank + 1.0)
        for rank, sid in enumerate(fts_ranked):
            fused[sid] = fused.get(sid, 0.0) + 1.0 / (rrf_k + rank + 1.0)
        for sid, rec in by_id.items():
            fused.setdefault(sid, 0.0)
            if rec.is_exclusive:
                fused[sid] += 0.002

        ordered = [by_id[sid] for sid in sorted(by_id.keys(), key=lambda sid: (-fused[sid], -by_id[sid].usage_count, sid))]
        fresh = [rec for rec in ordered if rec.alias not in recent_set]
        cooled = [rec for rec in ordered if rec.alias in recent_set]
        return (fresh + cooled)[:limit]

    def get_vector_index_stats(self, *, model: str, dim: int) -> dict:
        """统计记忆、历史情景切片和表情包的向量索引覆盖情况。"""
        with closing(self._connect()) as db:
            mem_total = int(db.execute("SELECT COUNT(*) FROM memories WHERE status = 'active'").fetchone()[0])
            mem_indexed = int(
                db.execute(
                    """
                    SELECT COUNT(*) FROM memories m
                    JOIN memory_vectors v ON v.memory_id = m.id
                    WHERE m.status = 'active' AND v.model = ? AND v.dim = ?
                    """,
                    (model, int(dim)),
                ).fetchone()[0]
            )
            ep_total = int(db.execute("SELECT COUNT(*) FROM turn_episodes").fetchone()[0])
            ep_indexed = int(
                db.execute(
                    """
                    SELECT COUNT(*) FROM turn_episodes
                    WHERE vec IS NOT NULL AND model = ? AND dim = ?
                    """,
                    (model, int(dim)),
                ).fetchone()[0]
            )
            stk_total = int(db.execute("SELECT COUNT(*) FROM stickers WHERE enabled = 1").fetchone()[0])
            stk_indexed = int(
                db.execute(
                    """
                    SELECT COUNT(*) FROM stickers s
                    JOIN sticker_vectors v ON v.sticker_id = s.id
                    WHERE s.enabled = 1 AND v.model = ? AND v.dim = ?
                    """,
                    (model, int(dim)),
                ).fetchone()[0]
            )
        return {
            "model": model,
            "dim": int(dim),
            "memories_total": mem_total,
            "memories_indexed": mem_indexed,
            "episodes_total": ep_total,
            "episodes_indexed": ep_indexed,
            "stickers_total": stk_total,
            "stickers_indexed": stk_indexed,
        }

    # ---------- 长寿命窗口滚动摘要与增量轮次 ----------

    def get_session_summary(self, scope_key: str) -> SessionSummaryRecord | None:
        with self._connection(readonly=True) as db:
            r = db.execute("SELECT * FROM session_summaries WHERE scope_key = ?", (scope_key,)).fetchone()
        if not r:
            return None
        return SessionSummaryRecord(
            scope_key=str(r["scope_key"]),
            summary=str(r["summary"] or ""),
            last_turn_id=int(r["last_turn_id"] or 0),
            turns_compacted=int(r["turns_compacted"] or 0),
            window_started_at=float(r["window_started_at"] or 0.0),
            compacted_at=float(r["compacted_at"] or 0.0),
            cooled=bool(r["cooled"]),
            updated_at=float(r["updated_at"] or 0.0),
        )

    def save_session_summary(
        self,
        scope_key: str,
        *,
        summary: str,
        last_turn_id: int,
        turns_compacted: int,
        window_started_at: float | None = None,
        cooled: bool = False,
        now: float | None = None,
    ) -> SessionSummaryRecord:
        ts = time.time() if now is None else float(now)
        win_start = ts if window_started_at is None else float(window_started_at)
        clean = (summary or "").strip()[:600]
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO session_summaries (
                    scope_key, summary, last_turn_id, turns_compacted,
                    window_started_at, compacted_at, cooled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope_key,
                    clean,
                    int(last_turn_id),
                    int(turns_compacted),
                    win_start,
                    ts,
                    int(bool(cooled)),
                    ts,
                ),
            )
        rec = self.get_session_summary(scope_key)
        assert rec is not None
        return rec

    def mark_session_summary_cooled(self, scope_key: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO session_summaries (
                    scope_key, summary, last_turn_id, turns_compacted,
                    window_started_at, compacted_at, cooled, updated_at
                ) VALUES (?, '', 0, 0, ?, ?, 1, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    cooled = 1,
                    window_started_at = excluded.window_started_at,
                    updated_at = excluded.updated_at
                """,
                (scope_key, ts, ts, ts),
            )

    def latest_turn_id(self, scope_key: str) -> int:
        with closing(self._connect()) as db:
            r = db.execute("SELECT MAX(id) FROM turns WHERE scope_key = ?", (scope_key,)).fetchone()
        return int(r[0] or 0) if r else 0

    def latest_turn_time(self, scope_key: str) -> float:
        with self._connection(readonly=True) as db:
            r = db.execute("SELECT MAX(created_at) FROM turns WHERE scope_key = ?", (scope_key,)).fetchone()
        return float(r[0] or 0.0) if r else 0.0

    def count_turns_since(self, scope_key: str, after_turn_id: int) -> int:
        with closing(self._connect()) as db:
            r = db.execute(
                "SELECT COUNT(*) FROM turns WHERE scope_key = ? AND id > ?",
                (scope_key, int(after_turn_id)),
            ).fetchone()
        return int(r[0] or 0) if r else 0

    def turns_after_id(self, scope_key: str, after_turn_id: int, *, limit: int = 60) -> list[tuple[int, TurnRecord]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT id, role, sender_id, sender_label, msg_id, reply_to_msg_id,
                       content, image_note, sticker, created_at, exclude_recall
                FROM turns
                WHERE scope_key = ? AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (scope_key, int(after_turn_id), max(1, int(limit))),
            ).fetchall()
        return [
            (
                int(r["id"]),
                TurnRecord(
                    role=r["role"],
                    sender_id=r["sender_id"],
                    sender_label=r["sender_label"],
                    msg_id=r["msg_id"],
                    reply_to_msg_id=r["reply_to_msg_id"],
                    content=r["content"],
                    image_note=r["image_note"],
                    sticker=r["sticker"],
                    created_at=r["created_at"],
                    exclude_recall=bool(r["exclude_recall"]),
                ),
            )
            for r in rows
        ]

    # ---------- 定期记忆整理归纳与一键撤销（严格保护 pinned = 1） ----------

    def scope_memory_volume(self, scope_key: str, *, exclude_pinned: bool = True) -> dict:
        pin_clause = " AND pinned = 0" if exclude_pinned else ""
        with closing(self._connect()) as db:
            row = db.execute(
                f"SELECT COUNT(*), COALESCE(SUM(LENGTH(content)), 0) FROM memories WHERE scope_key = ? AND status = 'active'{pin_clause}",
                (scope_key,),
            ).fetchone()
            # 单条更正、过期清理和档案卡也写撤销日志，不能用它们重置整库整理进度。
            last_row = db.execute(
                "SELECT CAST(value AS REAL) FROM kv_state WHERE key=?",
                (f"memory_bulk_scan_at:{scope_key}",),
            ).fetchone()
            latest_at = float(last_row[0] or 0.0) if last_row else 0.0
            new_row = db.execute(
                f"SELECT COUNT(*) FROM memories WHERE scope_key = ? AND status = 'active' AND created_at > ?{pin_clause}",
                (scope_key, latest_at),
            ).fetchone()
        return {
            "count": int(row[0] or 0) if row else 0,
            "total_chars": int(row[1] or 0) if row else 0,
            "latest_consolidation_at": latest_at,
            "new_since_last": int(new_row[0] or 0) if new_row else 0,
        }

    def list_active_memories_with_vectors(
        self,
        scope_key: str,
        *,
        model: str,
        dim: int,
        exclude_pinned: bool = True,
    ) -> list[tuple[MemoryRecord, array.array]]:
        pin_clause = " AND m.pinned = 0" if exclude_pinned else ""
        with closing(self._connect()) as db:
            rows = db.execute(
                f"""
                SELECT m.*, v.vec AS v_vec
                FROM memories m
                LEFT JOIN memory_vectors v
                  ON v.memory_id = m.id AND v.model = ? AND v.dim = ?
                WHERE m.scope_key = ? AND m.status = 'active'{pin_clause}
                ORDER BY m.updated_at ASC, m.id ASC
                """,
                (model, int(dim), scope_key),
            ).fetchall()
        out: list[tuple[MemoryRecord, array.array]] = []
        for r in rows:
            vec = unpack_vector(r["v_vec"]) if r["v_vec"] is not None else array.array("f")
            out.append((self._row_to_memory(r), vec))
        return out

    def apply_consolidation_merge(
        self,
        scope_key: str,
        source_ids: Sequence[int],
        merged_content: str,
        *,
        reason: str = "",
        category: str = "consolidated",
        subject: str = "",
        trigger_tags: str = "",
        importance: int | None = None,
        respect_lock: bool = False,
        now: float | None = None,
    ) -> tuple[int, int] | None:
        """事务内将同作用域非置顶的多条活跃记忆合并为 1 条（支持普通归纳与 entity_dossier 实体档案卡）并保留可撤销日志。"""
        clean_text = (merged_content or "").strip()[:240]
        uniq_ids = list(dict.fromkeys(int(mid) for mid in source_ids if isinstance(mid, int) and not isinstance(mid, bool)))
        if not clean_text or len(uniq_ids) < 2:
            return None
        ts = time.time() if now is None else float(now)
        placeholders = ",".join("?" for _ in uniq_ids)
        lock_sql = " AND tier_locked = 0" if respect_lock else ""
        with closing(self._connect()) as db, db:
            rows = db.execute(
                f"""
                SELECT id, importance, subject, trigger_tags FROM memories
                WHERE scope_key = ? AND status = 'active' AND pinned = 0{lock_sql} AND id IN ({placeholders})
                """,
                (scope_key, *uniq_ids),
            ).fetchall()
            valid_ids = sorted(int(r["id"]) for r in rows)
            if len(valid_ids) < 2 or (respect_lock and len(valid_ids) != len(uniq_ids)):
                return None

            max_imp = max((int(r["importance"] or 5) for r in rows), default=5)
            eff_imp = max(1, min(10, int(importance))) if importance is not None else max(5, min(8, max_imp))
            eff_cat = (category or "consolidated").strip()[:32] or "consolidated"
            eff_subj = (subject or "").strip()[:40]
            if not eff_subj:
                subjs = [str(r["subject"] or "").strip() for r in rows if str(r["subject"] or "").strip()]
                if subjs and len(set(s.casefold() for s in subjs)) == 1:
                    eff_subj = subjs[0][:40]
            merged_tags = clean_tags(
                ",".join(
                    p for p in [trigger_tags, *(str(r["trigger_tags"] or "") for r in rows)] if p
                )
            )

            # 先标记旧条目为 superseded 并移出检索索引（避免与唯一活跃内容索引冲突）
            vp = ",".join("?" for _ in valid_ids)
            db.execute(
                f"UPDATE memories SET status = 'superseded', updated_at = ? WHERE id IN ({vp})",
                (ts, *valid_ids),
            )
            db.execute(f"DELETE FROM memories_fts WHERE memory_id IN ({vp})", valid_ids)
            db.execute(f"DELETE FROM memory_vectors WHERE memory_id IN ({vp})", valid_ids)
            db.execute(f"DELETE FROM memory_graph_edges WHERE memory_id IN ({vp})", valid_ids)

            toks = _tokenize_zh(memory_document(clean_text, merged_tags))
            cur = db.execute(
                """
                INSERT INTO memories (
                    scope_key, source, category, content, tokens, status, supersedes_id,
                    pinned, tier, importance, subject, trigger_tags, created_at, updated_at
                ) VALUES (?, 'consolidated', ?, ?, ?, 'active', ?, 0, ?, ?, ?, ?, ?, ?)
                """,
                (scope_key, eff_cat, clean_text, toks, valid_ids[0], TIER_OPUS, eff_imp, eff_subj, merged_tags, ts, ts),
            )
            new_id = int(cur.lastrowid)
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (new_id, scope_key, toks),
            )
            self._sync_memory_graph_edges(db, new_id, scope_key, clean_text, subject=eff_subj, trigger_tags=merged_tags)
            log_cur = db.execute(
                """
                INSERT INTO consolidation_logs (
                    scope_key, action, source_ids_json, new_memory_id, reason, reverted, created_at
                ) VALUES (?, 'merge', ?, ?, ?, 0, ?)
                """,
                (scope_key, json.dumps(valid_ids), new_id, (reason or "").strip()[:160], ts),
            )
            return new_id, int(log_cur.lastrowid)

    def apply_memory_reconcile_update(
        self,
        scope_key: str,
        source_ids: Sequence[int],
        updated_content: str,
        *,
        reason: str = "",
        source: str = "learned",
        subject: str = "",
        trigger_tags: str = "",
        tier: int | str | None = None,
        importance: int | None = None,
        expires_at: float | None = None,
        respect_lock: bool = True,
        now: float | None = None,
    ) -> tuple[int, int] | None:
        """Mem0 式事务对账更新：支持 1 条定向覆盖或 ≥2 条相似融合为 1 条最新记忆，并写入可撤销整理日志。"""
        clean_text = (updated_content or "").strip()[:240]
        uniq_ids = list(dict.fromkeys(int(mid) for mid in source_ids if isinstance(mid, int) and not isinstance(mid, bool)))
        if not clean_text or not uniq_ids:
            return None
        ts = time.time() if now is None else float(now)
        placeholders = ",".join("?" for _ in uniq_ids)
        lock_sql = " AND tier_locked = 0" if respect_lock else ""
        with closing(self._connect()) as db, db:
            rows = db.execute(
                f"""
                SELECT id, category, tier, importance, subject, trigger_tags, recall_count, last_recalled_at, expires_at
                FROM memories
                WHERE scope_key = ? AND status = 'active' AND pinned = 0{lock_sql} AND id IN ({placeholders})
                ORDER BY id ASC
                """,
                (scope_key, *uniq_ids),
            ).fetchall()
            valid_ids = [int(r["id"]) for r in rows]
            if not valid_ids or (respect_lock and len(valid_ids) != len(uniq_ids)):
                return None
            # 防止与其它未被替换的活跃记忆完全撞车
            vp = ",".join("?" for _ in valid_ids)
            if db.execute(
                f"SELECT 1 FROM memories WHERE scope_key = ? AND status = 'active' AND content = ? AND id NOT IN ({vp})",
                (scope_key, clean_text, *valid_ids),
            ).fetchone():
                return None

            primary = rows[-1]
            best_tier = min(
                (int(r["tier"]) for r in rows if int(r["tier"] or 2) in (2, 3)),
                default=TIER_OPUS,
            )
            eff_tier = normalize_tier(tier, default=best_tier) if tier is not None else best_tier
            if eff_tier == TIER_MYTHOS:
                eff_tier = TIER_OPUS
            max_imp = max((int(r["importance"] or 5) for r in rows), default=5)
            eff_imp = max(1, min(10, int(importance))) if importance is not None else max(4, min(8, max_imp))
            eff_subj = (subject or "").strip()[:40]
            if not eff_subj:
                for r in reversed(rows):
                    if str(r["subject"] or "").strip():
                        eff_subj = str(r["subject"]).strip()[:40]
                        break
            merged_tags = clean_tags(
                ",".join(p for p in [trigger_tags, *(str(r["trigger_tags"] or "") for r in rows)] if p)
            )
            total_recalls = sum(int(r["recall_count"] or 0) for r in rows)
            latest_recall = max((float(r["last_recalled_at"] or 0.0) for r in rows), default=0.0)
            eff_expires = (
                float(primary["expires_at"] or 0.0)
                if expires_at is None
                else max(0.0, float(expires_at))
            )
            eff_cat = str(primary["category"] or "group_note") or "group_note"

            db.execute(
                f"UPDATE memories SET status = 'superseded', updated_at = ? WHERE id IN ({vp})",
                (ts, *valid_ids),
            )
            db.execute(f"DELETE FROM memories_fts WHERE memory_id IN ({vp})", valid_ids)
            db.execute(f"DELETE FROM memory_vectors WHERE memory_id IN ({vp})", valid_ids)
            db.execute(f"DELETE FROM memory_graph_edges WHERE memory_id IN ({vp})", valid_ids)

            toks = _tokenize_zh(f"{clean_text} {eff_subj} {merged_tags}".strip())
            cur = db.execute(
                """
                INSERT INTO memories (
                    scope_key, source, category, content, tokens, status, supersedes_id,
                    pinned, trigger_tags, tier, importance, subject, recall_count, last_recalled_at,
                    pending_mythos, tier_locked, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, 0, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                """,
                (
                    scope_key, source, eff_cat, clean_text, toks, valid_ids[0],
                    merged_tags, eff_tier, eff_imp, eff_subj, total_recalls, latest_recall,
                    eff_expires, ts, ts,
                ),
            )
            new_id = int(cur.lastrowid)
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (new_id, scope_key, toks),
            )
            self._sync_memory_graph_edges(db, new_id, scope_key, clean_text, subject=eff_subj, trigger_tags=merged_tags)
            log_action = "update" if len(valid_ids) == 1 else "merge"
            log_cur = db.execute(
                """
                INSERT INTO consolidation_logs (
                    scope_key, action, source_ids_json, new_memory_id, reason, reverted, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?)
                """,
                (scope_key, log_action, json.dumps(valid_ids), new_id, (reason or "智能更新覆盖旧记忆").strip()[:160], ts),
            )
            return new_id, int(log_cur.lastrowid)

    def apply_consolidation_archive(
        self,
        scope_key: str,
        memory_id: int,
        *,
        reason: str = "",
        respect_lock: bool = False,
        now: float | None = None,
    ) -> int | None:
        """事务内软归档同作用域非置顶过期记忆并记录可撤销日志。"""
        ts = time.time() if now is None else float(now)
        mid = int(memory_id)
        lock_sql = " AND tier_locked = 0" if respect_lock else ""
        with closing(self._connect()) as db, db:
            row = db.execute(
                f"SELECT id FROM memories WHERE id = ? AND scope_key = ? AND status = 'active' AND pinned = 0{lock_sql}",
                (mid, scope_key),
            ).fetchone()
            if not row:
                return None
            db.execute("UPDATE memories SET status = 'archived', updated_at = ? WHERE id = ?", (ts, mid))
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (mid,))
            db.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (mid,))
            db.execute("DELETE FROM memory_graph_edges WHERE memory_id = ?", (mid,))
            log_cur = db.execute(
                """
                INSERT INTO consolidation_logs (
                    scope_key, action, source_ids_json, new_memory_id, reason, reverted, created_at
                ) VALUES (?, 'archive', ?, NULL, ?, 0, ?)
                """,
                (scope_key, json.dumps([mid]), (reason or "").strip()[:160], ts),
            )
            return int(log_cur.lastrowid)

    def list_consolidation_logs(self, scope_key: str, *, limit: int = 30) -> list[ConsolidationLogRecord]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT * FROM consolidation_logs
                WHERE scope_key = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, max(1, int(limit))),
            ).fetchall()
        out: list[ConsolidationLogRecord] = []
        for r in rows:
            try:
                raw_ids = json.loads(str(r["source_ids_json"] or "[]"))
                sids = tuple(int(x) for x in raw_ids if isinstance(x, int))
            except (json.JSONDecodeError, TypeError, ValueError):
                sids = ()
            out.append(
                ConsolidationLogRecord(
                    id=int(r["id"]),
                    scope_key=str(r["scope_key"]),
                    action=str(r["action"]),
                    source_ids=sids,
                    new_memory_id=int(r["new_memory_id"]) if r["new_memory_id"] is not None else None,
                    reason=str(r["reason"] or ""),
                    reverted=bool(r["reverted"]),
                    created_at=float(r["created_at"] or 0.0),
                )
            )
        return out

    def revert_consolidation_log(self, scope_key: str, log_id: int) -> bool:
        """一键撤销指定整理日志：还原原记忆与 FTS5 索引，软归档合并产出的新记忆。"""
        ts = time.time()
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM consolidation_logs WHERE id = ? AND scope_key = ? AND reverted = 0",
                (int(log_id), scope_key),
            ).fetchone()
            if not row:
                return False
            action = str(row["action"])
            new_mid = int(row["new_memory_id"]) if row["new_memory_id"] is not None else None
            try:
                sids = [int(x) for x in json.loads(str(row["source_ids_json"] or "[]")) if isinstance(x, int)]
            except (json.JSONDecodeError, TypeError, ValueError):
                sids = []

            if action in ("merge", "update") and new_mid is not None:
                db.execute(
                    "UPDATE memories SET status = 'archived', updated_at = ? WHERE id = ? AND scope_key = ?",
                    (ts, new_mid, scope_key),
                )
                db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (new_mid,))
                db.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (new_mid,))
                db.execute("DELETE FROM memory_graph_edges WHERE memory_id = ?", (new_mid,))

            for sid in sids:
                m_row = db.execute(
                    "SELECT id, content, subject, trigger_tags FROM memories WHERE id = ? AND scope_key = ?",
                    (sid, scope_key),
                ).fetchone()
                if not m_row:
                    continue
                toks = _tokenize_zh(f"{m_row['content']} {m_row['subject'] or ''} {m_row['trigger_tags'] or ''}".strip())
                try:
                    db.execute(
                        "UPDATE memories SET status = 'active', tokens = ?, updated_at = ? WHERE id = ?",
                        (toks, ts, sid),
                    )
                    db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (sid,))
                    db.execute(
                        "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                        (sid, scope_key, toks),
                    )
                    self._sync_memory_graph_edges(
                        db,
                        sid,
                        scope_key,
                        str(m_row["content"] or ""),
                        subject=str(m_row["subject"] or ""),
                        trigger_tags=str(m_row["trigger_tags"] or ""),
                    )
                except sqlite3.IntegrityError:
                    # 极少数已有完全相同内容处于活跃态时跳过冲突恢复
                    continue

            db.execute("UPDATE consolidation_logs SET reverted = 1 WHERE id = ?", (int(log_id),))
            return True

    # ==================== 通用聊天派任务（盯梢/订阅/提醒）持久化 ====================

    @staticmethod
    def _row_to_watch_task(row: sqlite3.Row) -> dict[str, Any]:
        try:
            params = json.loads(row["params_json"] or "{}")
            if not isinstance(params, dict):
                params = {}
        except json.JSONDecodeError:
            params = {}
        try:
            cursor = json.loads(row["cursor_json"] or "{}")
            if not isinstance(cursor, dict):
                cursor = {}
        except json.JSONDecodeError:
            cursor = {}
        return {
            "id": int(row["id"]),
            "plugin_id": str(row["plugin_id"] or ""),
            "task_type": str(row["task_type"] or "generic"),
            "target_key": str(row["target_key"] or ""),
            "target_label": str(row["target_label"] or ""),
            "params": params,
            "cursor": cursor,
            "status": str(row["status"] or "active"),
            "poll_interval_sec": int(row["poll_interval_sec"] or 600),
            "last_checked_at": float(row["last_checked_at"] or 0.0),
            "last_event_at": float(row["last_event_at"] or 0.0),
            "last_error": str(row["last_error"] or ""),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    @staticmethod
    def _row_to_watch_event(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "task_id": int(row["task_id"]),
            "plugin_id": str(row["plugin_id"] or ""),
            "event_uid": str(row["event_uid"] or ""),
            "author": str(row["author"] or ""),
            "summary": str(row["summary"] or ""),
            "raw_text": str(row["raw_text"] or ""),
            "source_url": str(row["source_url"] or ""),
            "published_at": str(row["published_at"] or ""),
            "created_at": float(row["created_at"] or 0.0),
            "delivered_via": str(row["delivered_via"] or ""),
            "delivered_at": float(row["delivered_at"] or 0.0),
        }

    def upsert_watch_task(
        self,
        *,
        plugin_id: str,
        task_type: str,
        target_key: str,
        target_label: str,
        params: dict[str, Any] | None = None,
        cursor: dict[str, Any] | None = None,
        status: str = "active",
        poll_interval_sec: int = 600,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        pid = str(plugin_id or "").strip()
        ttype = str(task_type or "generic").strip() or "generic"
        tkey = str(target_key or "").strip().lower()
        tlabel = str(target_label or tkey).strip()
        if not pid or not tkey:
            raise ValueError("plugin_id 与 target_key 不能为空")
        st = status if status in ("active", "paused", "error") else "active"
        interval = max(60, min(86400, int(poll_interval_sec or 600)))
        params_str = json.dumps(params or {}, ensure_ascii=False)
        cursor_str = json.dumps(cursor or {}, ensure_ascii=False)
        with closing(self._connect()) as db, db:
            existing = db.execute(
                "SELECT * FROM watch_tasks WHERE plugin_id = ? AND task_type = ? AND target_key = ?",
                (pid, ttype, tkey),
            ).fetchone()
            if existing is not None:
                merged_cursor = cursor_str if cursor is not None else str(existing["cursor_json"] or "{}")
                db.execute(
                    """
                    UPDATE watch_tasks
                    SET target_label = ?, params_json = ?, cursor_json = ?, status = ?,
                        poll_interval_sec = ?, last_error = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (tlabel, params_str, merged_cursor, st, interval, ts, int(existing["id"])),
                )
                row = db.execute("SELECT * FROM watch_tasks WHERE id = ?", (int(existing["id"]),)).fetchone()
            else:
                cur = db.execute(
                    """
                    INSERT INTO watch_tasks (
                        plugin_id, task_type, target_key, target_label, params_json, cursor_json,
                        status, poll_interval_sec, last_checked_at, last_event_at, last_error,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '', ?, ?)
                    """,
                    (pid, ttype, tkey, tlabel, params_str, cursor_str, st, interval, ts, ts),
                )
                row = db.execute("SELECT * FROM watch_tasks WHERE id = ?", (int(cur.lastrowid),)).fetchone()
        return self._row_to_watch_task(row)

    def get_watch_task(self, task_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM watch_tasks WHERE id = ?", (int(task_id),)).fetchone()
        return self._row_to_watch_task(row) if row is not None else None

    def get_watch_task_by_target(self, plugin_id: str, task_type: str, target_key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM watch_tasks WHERE plugin_id = ? AND task_type = ? AND target_key = ?",
                (str(plugin_id or "").strip(), str(task_type or "generic").strip(), str(target_key or "").strip().lower()),
            ).fetchone()
        return self._row_to_watch_task(row) if row is not None else None

    def list_watch_tasks(self, *, plugin_id: str = "", status: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if plugin_id:
            clauses.append("plugin_id = ?")
            args.append(str(plugin_id).strip())
        if status:
            clauses.append("status = ?")
            args.append(str(status).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT * FROM watch_tasks {where} ORDER BY created_at ASC, id ASC",
                args,
            ).fetchall()
        return [self._row_to_watch_task(r) for r in rows]

    def update_watch_task_state(
        self,
        task_id: int,
        *,
        status: str | None = None,
        cursor: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        poll_interval_sec: int | None = None,
        last_checked_at: float | None = None,
        last_event_at: float | None = None,
        last_error: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        sets: list[str] = ["updated_at = ?"]
        args: list[Any] = [ts]
        if status is not None and status in ("active", "paused", "error"):
            sets.append("status = ?")
            args.append(status)
        if cursor is not None:
            sets.append("cursor_json = ?")
            args.append(json.dumps(cursor, ensure_ascii=False))
        if params is not None:
            sets.append("params_json = ?")
            args.append(json.dumps(params, ensure_ascii=False))
        if poll_interval_sec is not None:
            sets.append("poll_interval_sec = ?")
            args.append(max(60, min(86400, int(poll_interval_sec))))
        if last_checked_at is not None:
            sets.append("last_checked_at = ?")
            args.append(float(last_checked_at))
        if last_event_at is not None:
            sets.append("last_event_at = ?")
            args.append(float(last_event_at))
        if last_error is not None:
            sets.append("last_error = ?")
            args.append(str(last_error)[:240])
        args.append(int(task_id))
        with closing(self._connect()) as db, db:
            cur = db.execute(f"UPDATE watch_tasks SET {', '.join(sets)} WHERE id = ?", args)
            if cur.rowcount == 0:
                return None
            row = db.execute("SELECT * FROM watch_tasks WHERE id = ?", (int(task_id),)).fetchone()
        return self._row_to_watch_task(row) if row is not None else None

    def delete_watch_task(self, task_id: int) -> bool:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM watch_events WHERE task_id = ?", (int(task_id),))
            cur = db.execute("DELETE FROM watch_tasks WHERE id = ?", (int(task_id),))
            return cur.rowcount > 0

    def insert_watch_events(
        self,
        *,
        task_id: int,
        plugin_id: str,
        events: list[dict[str, Any]],
        max_keep: int = 200,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        if not events:
            return []
        ts = time.time() if now is None else float(now)
        pid = str(plugin_id or "").strip()
        inserted_ids: list[int] = []
        with closing(self._connect()) as db, db:
            if not db.execute("SELECT 1 FROM watch_tasks WHERE id=? AND plugin_id=?", (task_id, pid)).fetchone():
                return []
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                uid = str(ev.get("event_uid") or "").strip()
                summary = str(ev.get("summary") or "").strip()
                if not uid or not summary:
                    continue
                cur = db.execute(
                    """
                    INSERT OR IGNORE INTO watch_events (
                        task_id, plugin_id, event_uid, author, summary, raw_text,
                        source_url, published_at, created_at, delivered_via, delivered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0)
                    """,
                    (
                        int(task_id),
                        pid,
                        uid[:120],
                        str(ev.get("author") or "")[:80],
                        summary[:600],
                        str(ev.get("raw_text") or summary)[:1600],
                        str(ev.get("source_url") or "")[:300],
                        str(ev.get("published_at") or "")[:64],
                        float(ev.get("created_at") or ts),
                    ),
                )
                if cur.rowcount > 0 and cur.lastrowid:
                    inserted_ids.append(int(cur.lastrowid))
            if inserted_ids:
                db.execute(
                    "UPDATE watch_tasks SET last_event_at = ?, updated_at = ? WHERE id = ?",
                    (ts, ts, int(task_id)),
                )
                keep = max(20, int(max_keep or 200))
                db.execute(
                    """
                    DELETE FROM watch_events
                    WHERE id NOT IN (
                        SELECT id FROM watch_events ORDER BY created_at DESC, id DESC LIMIT ?
                    )
                    """,
                    (keep,),
                )
            if not inserted_ids:
                return []
            marks = ",".join("?" for _ in inserted_ids)
            rows = db.execute(
                f"SELECT * FROM watch_events WHERE id IN ({marks}) ORDER BY created_at ASC, id ASC",
                inserted_ids,
            ).fetchall()
        return [self._row_to_watch_event(r) for r in rows]

    def list_watch_events(
        self,
        *,
        plugin_id: str = "",
        task_id: int | None = None,
        unread_only: bool = False,
        since_ts: float = 0.0,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if plugin_id:
            clauses.append("plugin_id = ?")
            args.append(str(plugin_id).strip())
        if task_id is not None:
            clauses.append("task_id = ?")
            args.append(int(task_id))
        if unread_only:
            clauses.append("delivered_via = ''")
        if since_ts > 0:
            clauses.append("created_at >= ?")
            args.append(float(since_ts))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(100, int(limit or 20)))
        args.append(lim)
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT * FROM watch_events {where} ORDER BY created_at DESC, id DESC LIMIT ?",
                args,
            ).fetchall()
        return [self._row_to_watch_event(r) for r in rows]

    def get_unread_watch_events(self, event_ids: set[int]) -> list[dict]:
        if not event_ids:
            return []
        ids = sorted(event_ids, reverse=True)[:24]
        marks = ",".join("?" for _ in ids)
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute(
                f"SELECT id,author,summary FROM watch_events WHERE delivered_via='' AND id IN ({marks})", ids
            )]

    def mark_watch_events_delivered(
        self,
        event_ids: list[int],
        *,
        via: str = "chat_mention",
        now: float | None = None,
    ) -> int:
        clean_ids = [int(i) for i in event_ids if int(i) > 0]
        if not clean_ids:
            return 0
        ts = time.time() if now is None else float(now)
        via_clean = str(via or "chat_mention").strip()[:32]
        marks = ",".join("?" for _ in clean_ids)
        with closing(self._connect()) as db, db:
            cur = db.execute(
                f"UPDATE watch_events SET delivered_via = ?, delivered_at = ? WHERE id IN ({marks}) AND delivered_via = ''",
                [via_clean, ts, *clean_ids],
            )
            return int(cur.rowcount)

    def unread_watch_counts(self) -> dict[int, int]:
        """按任务统计全部未读，不受列表分页上限影响。"""
        with closing(self._connect()) as db:
            return dict(db.execute(
                "SELECT task_id, COUNT(*) FROM watch_events WHERE delivered_via='' GROUP BY task_id"
            ))

    def dismiss_all_watch_events(self) -> int:
        with closing(self._connect()) as db, db:
            return db.execute(
                "UPDATE watch_events SET delivered_via='dismissed', delivered_at=? WHERE delivered_via=''",
                (time.time(),),
            ).rowcount

    def count_unread_watch_events(self, *, plugin_id: str = "") -> int:
        with closing(self._connect()) as db:
            if plugin_id:
                row = db.execute(
                    "SELECT COUNT(*) AS c FROM watch_events WHERE delivered_via = '' AND plugin_id = ?",
                    (str(plugin_id).strip(),),
                ).fetchone()
            else:
                row = db.execute("SELECT COUNT(*) AS c FROM watch_events WHERE delivered_via = ''").fetchone()
        return int(row["c"]) if row is not None else 0

    @staticmethod
    def _row_to_sticker(row: sqlite3.Row) -> StickerRecord:
        return StickerRecord(
            id=int(row["id"]),
            legacy_id=row["legacy_id"],
            alias=row["alias"],
            file_name=row["file_name"],
            fmt=row["fmt"],
            is_exclusive=bool(row["is_exclusive"]),
            tags=row["tags"],
            scene=row["scene"],
            description=row["description"],
            enabled=bool(row["enabled"]),
            usage_count=int(row["usage_count"]),
            last_used_at=float(row["last_used_at"]),
            created_at=float(row["created_at"]),
        )

    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> MemoryRecord:
        keys = row.keys()
        pinned = bool(row["pinned"]) if "pinned" in keys else False
        raw_tier = int(row["tier"]) if ("tier" in keys and row["tier"] in (1, 2, 3)) else (TIER_MYTHOS if pinned else TIER_OPUS)
        if pinned:
            raw_tier = TIER_MYTHOS
        return MemoryRecord(
            id=int(row["id"]),
            scope_key=row["scope_key"],
            source=row["source"],
            category=row["category"],
            content=row["content"],
            status=row["status"],
            supersedes_id=row["supersedes_id"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            pinned=(raw_tier == TIER_MYTHOS),
            trigger_tags=str(row["trigger_tags"] or "") if "trigger_tags" in keys else "",
            tier=raw_tier,
            importance=int(row["importance"]) if ("importance" in keys and row["importance"] is not None) else default_importance_for_tier(raw_tier),
            subject=str(row["subject"] or "") if "subject" in keys else "",
            recall_count=int(row["recall_count"] or 0) if "recall_count" in keys else 0,
            last_recalled_at=float(row["last_recalled_at"] or 0.0) if "last_recalled_at" in keys else 0.0,
            pending_mythos=bool(row["pending_mythos"]) if "pending_mythos" in keys else False,
            tier_locked=bool(row["tier_locked"]) if "tier_locked" in keys else False,
            expires_at=float(row["expires_at"] or 0.0) if "expires_at" in keys else 0.0,
        )
