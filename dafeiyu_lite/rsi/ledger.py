"""事务型 SQLite Code-RSI 实验与激活账本（严格分离生成预算与激活计数，杜绝并发穿透）。

继承自 QQBridge 闭环修复（rsi-closure-fix-20261115）：
1. 所有候选、评测结果、元策略归因与正式激活统一落盘 SQLite，作为单一事实来源；
2. 正式激活在 `BEGIN IMMEDIATE` 事务内校验滚动 24 小时上限与重复哈希拦截；
3. 生成预算与已完成评估的最终晋级解耦，防止预算耗尽阻塞已验证证据的收口；
4. 回滚操作携带幂等键，状态机 `requested -> switched -> verifying -> verified | recovery_failed` 完整可审计。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .models import CandidateRecord, CandidateState, MetaPolicy, RollbackOperation

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta_policies (
    policy_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    system_instructions TEXT NOT NULL,
    repair_instructions TEXT NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    model_id TEXT NOT NULL,
    meta_policy_id TEXT NOT NULL,
    status TEXT NOT NULL,
    accepted_candidate_id TEXT NOT NULL DEFAULT '',
    rounds_used INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    author_meta_policy_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    round_index INTEGER NOT NULL,
    patch_sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    rationale TEXT NOT NULL,
    diff_text TEXT NOT NULL,
    changed_files_json TEXT NOT NULL,
    diff_lines INTEGER NOT NULL,
    eval_report_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_candidates_ticket_sha
    ON candidates(ticket_id, patch_sha256);

CREATE INDEX IF NOT EXISTS idx_candidates_meta
    ON candidates(author_meta_policy_id, state);

CREATE TABLE IF NOT EXISTS activations (
    activation_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    source TEXT NOT NULL,
    from_sha TEXT NOT NULL,
    to_sha TEXT NOT NULL,
    patch_sha256 TEXT NOT NULL,
    activated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_activations_time
    ON activations(activated_at);

CREATE TABLE IF NOT EXISTS rollbacks (
    rollback_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    from_ref TEXT NOT NULL,
    to_ref TEXT NOT NULL,
    reason TEXT NOT NULL,
    state TEXT NOT NULL,
    verification_detail TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""


class RsiLedger:
    """SQLite Code-RSI 事务账本。"""

    def __init__(self, db_path: Path, *, max_activations_per_24h: int = 4) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_activations_per_24h = max(1, int(max_activations_per_24h))
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA_SQL)

    def upsert_meta_policy(self, policy: MetaPolicy) -> None:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO meta_policies
                        (policy_id, version, name, system_instructions, repair_instructions, parent_id, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(policy_id) DO UPDATE SET
                        name=excluded.name,
                        status=excluded.status
                    """,
                    (
                        policy.policy_id,
                        policy.version,
                        policy.name,
                        policy.system_instructions,
                        policy.repair_instructions,
                        policy.parent_id,
                        policy.status,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def start_experiment(
        self,
        *,
        ticket_id: str,
        category: str,
        title: str,
        base_sha: str,
        model_id: str,
        meta_policy_id: str,
    ) -> str:
        exp_id = f"exp_{secrets.token_hex(6)}"
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO experiments
                        (experiment_id, ticket_id, category, title, base_sha, model_id, meta_policy_id, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
                    """,
                    (exp_id, ticket_id, category, title, base_sha, model_id, meta_policy_id, now, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return exp_id

    def finish_experiment(
        self,
        *,
        experiment_id: str,
        status: str,
        accepted_candidate_id: str = "",
        rounds_used: int = 0,
        summary: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE experiments
                    SET status=?, accepted_candidate_id=?, rounds_used=?, summary_json=?, updated_at=?
                    WHERE experiment_id=?
                    """,
                    (
                        status,
                        accepted_candidate_id,
                        int(rounds_used),
                        json.dumps(summary or {}, ensure_ascii=False),
                        now,
                        experiment_id,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def has_rejected_patch_hash(self, ticket_id: str, patch_sha256: str) -> bool:
        """检查该任务下是否已拒绝或隔离过完全相同的补丁哈希（防死循环反复提出同一坏补丁）。"""
        if not patch_sha256:
            return False
        rejected_states = (
            str(CandidateState.REJECTED_GUARDRAIL),
            str(CandidateState.REJECTED_SYNTAX),
            str(CandidateState.REJECTED_TARGET),
            str(CandidateState.REJECTED_REGRESSION),
            str(CandidateState.REJECTED_HOLDOUT),
            str(CandidateState.REJECTED_BENCHMARK),
            str(CandidateState.QUARANTINED),
        )
        placeholders = ",".join("?" for _ in rejected_states)
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT 1 FROM candidates WHERE ticket_id=? AND patch_sha256=? AND state IN ({placeholders}) LIMIT 1",
                (ticket_id, patch_sha256, *rejected_states),
            ).fetchone()
            return row is not None

    def record_candidate(self, record: CandidateRecord) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO candidates (
                        candidate_id, experiment_id, ticket_id, author_meta_policy_id, model_id,
                        round_index, patch_sha256, state, hypothesis, rationale, diff_text,
                        changed_files_json, diff_lines, eval_report_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.candidate_id,
                        record.experiment_id,
                        record.ticket_id,
                        record.author_meta_policy_id,
                        record.model_id,
                        record.round_index,
                        record.patch_sha256,
                        str(record.state),
                        record.hypothesis,
                        record.rationale,
                        record.diff_text,
                        json.dumps(list(record.changed_files), ensure_ascii=False),
                        int(record.diff_lines),
                        json.dumps(record.eval_report.to_dict() if record.eval_report else {}, ensure_ascii=False),
                        record.created_at or time.time(),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def quarantine_candidate(self, candidate_id: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE candidates SET state=? WHERE candidate_id=?",
                    (str(CandidateState.QUARANTINED), candidate_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def count_activations_last_24h(self, *, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else float(now)) - 86400.0
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM activations WHERE activated_at >= ?",
                (cutoff,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def try_record_activation(
        self,
        *,
        candidate_id: str,
        ticket_id: str,
        source: str,
        from_sha: str,
        to_sha: str,
        patch_sha256: str,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """在单个 `BEGIN IMMEDIATE` 事务内统一校验 24 小时激活配额并落盘，避免并发穿透。"""
        ts = time.time() if now is None else float(now)
        cutoff = ts - 86400.0
        act_id = f"act_{secrets.token_hex(6)}"
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cnt_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM activations WHERE activated_at >= ?",
                    (cutoff,),
                ).fetchone()
                cnt = int(cnt_row["cnt"]) if cnt_row else 0
                if cnt >= self.max_activations_per_24h:
                    conn.execute("ROLLBACK")
                    return False, f"24h 激活限额已满 ({cnt}/{self.max_activations_per_24h})"

                cand_row = conn.execute(
                    "SELECT state FROM candidates WHERE candidate_id=?",
                    (candidate_id,),
                ).fetchone()
                if not cand_row or cand_row["state"] != str(CandidateState.ACCEPTED):
                    conn.execute("ROLLBACK")
                    return False, f"候选 {candidate_id} 非 accepted 状态，禁止激活"

                conn.execute(
                    """
                    INSERT INTO activations
                        (activation_id, candidate_id, ticket_id, source, from_sha, to_sha, patch_sha256, activated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (act_id, candidate_id, ticket_id, source, from_sha, to_sha, patch_sha256, ts),
                )
                conn.execute("COMMIT")
                return True, act_id
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def begin_rollback(
        self,
        *,
        idempotency_key: str,
        from_ref: str,
        to_ref: str,
        reason: str,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[RollbackOperation, bool]:
        """幂等创建回滚单；若 idempotency_key 已存在则直接返回原记录且 created=False。"""
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM rollbacks WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    conn.execute("COMMIT")
                    return self._row_to_rollback(existing), False
                rb_id = f"rb_{secrets.token_hex(6)}"
                conn.execute(
                    """
                    INSERT INTO rollbacks
                        (rollback_id, idempotency_key, from_ref, to_ref, reason, state, verification_detail, metadata_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'requested', '', ?, ?, ?)
                    """,
                    (rb_id, idempotency_key, from_ref, to_ref, reason, json.dumps(metadata or {}, ensure_ascii=False), now, now),
                )
                row = conn.execute("SELECT * FROM rollbacks WHERE rollback_id=?", (rb_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_rollback(row), True
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def update_rollback_state(
        self,
        rollback_id: str,
        *,
        state: str,
        verification_detail: str = "",
    ) -> RollbackOperation:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE rollbacks
                    SET state=?, verification_detail=?, updated_at=?
                    WHERE rollback_id=?
                    """,
                    (state, verification_detail, now, rollback_id),
                )
                row = conn.execute("SELECT * FROM rollbacks WHERE rollback_id=?", (rollback_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_rollback(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def meta_policy_stats(self, meta_policy_id: str) -> dict[str, Any]:
        """按作者元策略统计独立任务通过率、首轮命中率、护栏拦截率与盲测过拟合率。"""
        with closing(self._connect()) as conn:
            exps = conn.execute(
                "SELECT * FROM experiments WHERE meta_policy_id=? ORDER BY created_at ASC",
                (meta_policy_id,),
            ).fetchall()
            cands = conn.execute(
                "SELECT * FROM candidates WHERE author_meta_policy_id=? ORDER BY created_at ASC",
                (meta_policy_id,),
            ).fetchall()

        total_exps = len(exps)
        accepted_exps = sum(1 for e in exps if e["status"] == "accepted")
        first_round_accepts = sum(
            1 for c in cands if c["round_index"] == 1 and c["state"] == str(CandidateState.ACCEPTED)
        )
        guardrail_rejects = sum(1 for c in cands if c["state"] == str(CandidateState.REJECTED_GUARDRAIL))
        holdout_rejects = sum(1 for c in cands if c["state"] == str(CandidateState.REJECTED_HOLDOUT))
        accepted_diffs = [int(c["diff_lines"]) for c in cands if c["state"] == str(CandidateState.ACCEPTED)]
        return {
            "meta_policy_id": meta_policy_id,
            "experiments_total": total_exps,
            "experiments_accepted": accepted_exps,
            "pass_rate": round(accepted_exps / total_exps, 4) if total_exps else 0.0,
            "first_round_accepts": first_round_accepts,
            "candidates_total": len(cands),
            "guardrail_rejects": guardrail_rejects,
            "holdout_rejects": holdout_rejects,
            "avg_accepted_diff_lines": round(sum(accepted_diffs) / len(accepted_diffs), 1) if accepted_diffs else 0.0,
        }

    def list_experiments(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM experiments ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["summary"] = json.loads(item.pop("summary_json") or "{}")
            except json.JSONDecodeError:
                item["summary"] = {}
            out.append(item)
        return out

    @staticmethod
    def _row_to_rollback(row: sqlite3.Row) -> RollbackOperation:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return RollbackOperation(
            rollback_id=row["rollback_id"],
            idempotency_key=row["idempotency_key"],
            from_ref=row["from_ref"],
            to_ref=row["to_ref"],
            reason=row["reason"],
            state=row["state"],
            verification_detail=row["verification_detail"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            metadata=meta if isinstance(meta, dict) else {},
        )
