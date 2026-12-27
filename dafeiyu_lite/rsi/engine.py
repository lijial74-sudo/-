"""Code-RSI 闭环编排引擎、Level-2 元策略批次评估器与带恢复验证的回滚控制器。"""

from __future__ import annotations

import os
import secrets
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .evaluator import CodeEvaluator
from .guardrails import normalize_rel_path
from .ledger import RsiLedger
from .models import (
    CONTRACT_VERSION,
    CandidateRecord,
    CandidateState,
    EnvironmentContract,
    EvalReport,
    GuardrailReport,
    MetaPolicy,
    ProblemTicket,
    RollbackOperation,
)
from .patcher import (
    PatchApplicationError,
    apply_edits_in_memory,
    apply_edits_to_tree,
    compute_patch_sha256,
    render_unified_diff,
)
from .proposer import PatchProvider, build_proposal_prompt, build_repair_prompt
from .sandbox import read_files_snapshot, resolve_git_head_sha


@dataclass(slots=True)
class ExperimentRunResult:
    """单个任务单完整实验闭环（含多轮迭代自修）的汇总结果。"""

    experiment_id: str
    ticket_id: str
    meta_policy_id: str
    model_id: str
    status: str  # "accepted" | "rejected" | "inconclusive_precondition" | "inconclusive_contract"
    accepted_candidate: CandidateRecord | None = None
    candidates: list[CandidateRecord] = field(default_factory=list)
    precondition_detail: str = ""
    total_duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "ticket_id": self.ticket_id,
            "meta_policy_id": self.meta_policy_id,
            "model_id": self.model_id,
            "status": self.status,
            "rounds_used": len(self.candidates),
            "accepted_candidate_id": self.accepted_candidate.candidate_id if self.accepted_candidate else "",
            "accepted_diff_lines": self.accepted_candidate.diff_lines if self.accepted_candidate else 0,
            "precondition_detail": self.precondition_detail,
            "total_duration_ms": round(self.total_duration_ms, 1),
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(slots=True)
class MetaPolicyBatchReport:
    """Level-2 元策略跨任务批次对照报告（严格禁止凭自评或单次偶然通过晋级）。"""

    baseline_policy_id: str
    candidate_policy_id: str
    ticket_ids: tuple[str, ...]
    baseline_stats: dict[str, Any]
    candidate_stats: dict[str, Any]
    verdict: str  # "promote_candidate" | "keep_baseline" | "inconclusive"
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CodeRsiEngine:
    """代码级自我改进（Code-RSI）实验主引擎。"""

    def __init__(
        self,
        *,
        source_root: Path,
        ledger: RsiLedger,
        evaluator: CodeEvaluator | None = None,
    ) -> None:
        self.source_root = Path(source_root).resolve()
        self.ledger = ledger
        self.evaluator = evaluator or CodeEvaluator()

    async def run_ticket(
        self,
        *,
        ticket: ProblemTicket,
        provider: PatchProvider,
        meta_policy: MetaPolicy,
        max_rounds: int = 3,
        overlay_files: Mapping[str, str] | None = None,
        contract_override: EnvironmentContract | None = None,
    ) -> ExperimentRunResult:
        """在隔离沙箱内对单张任务单执行完整「预检 -> 提案 -> 护栏 -> 门禁/盲测 -> 迭代自修 -> 记账」闭环。"""
        t0 = time.perf_counter()
        self.ledger.upsert_meta_policy(meta_policy)
        base_sha = resolve_git_head_sha(self.source_root)
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

        contract = contract_override or EnvironmentContract(
            task_id=ticket.ticket_id,
            base_sha=base_sha,
            python_version=py_ver,
            model_id=str(getattr(provider, "model_id", "") or "unknown"),
            meta_policy_id=meta_policy.policy_id,
            allowed_files=tuple(normalize_rel_path(p) for p in ticket.target_files),
            contract_version=CONTRACT_VERSION,
        )

        exp_id = self.ledger.start_experiment(
            ticket_id=ticket.ticket_id,
            category=ticket.category,
            title=ticket.title,
            base_sha=contract.base_sha,
            model_id=contract.model_id,
            meta_policy_id=meta_policy.policy_id,
        )

        # Gate 0: 环境契约前置校验（不合法契约零 Token 消耗直接判 inconclusive_contract，绝不晋级）
        contract_err = contract.validate()
        if contract_err:
            self.ledger.finish_experiment(
                experiment_id=exp_id,
                status="inconclusive_contract",
                rounds_used=0,
                summary={"contract_error": contract_err},
            )
            return ExperimentRunResult(
                experiment_id=exp_id,
                ticket_id=ticket.ticket_id,
                meta_policy_id=meta_policy.policy_id,
                model_id=contract.model_id,
                status="inconclusive_contract",
                precondition_detail=f"环境契约无效: {contract_err}",
                total_duration_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # 0. 基线预检（确保 Bug 确实存在 / 优化前基线功能通过）
        pre_ok, pre_detail = self.evaluator.check_baseline_precondition(
            source_root=self.source_root,
            ticket=ticket,
            overlay_files=overlay_files,
        )
        if not pre_ok:
            self.ledger.finish_experiment(
                experiment_id=exp_id,
                status="inconclusive_precondition",
                rounds_used=0,
                summary={"precondition_detail": pre_detail},
            )
            return ExperimentRunResult(
                experiment_id=exp_id,
                ticket_id=ticket.ticket_id,
                meta_policy_id=meta_policy.policy_id,
                model_id=contract.model_id,
                status="inconclusive_precondition",
                precondition_detail=pre_detail,
                total_duration_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # 准备基线源码快照（合并实验注入 overlay，仅限允许文件）
        source_files = read_files_snapshot(self.source_root, ticket.target_files)
        if overlay_files:
            for rel, txt in overlay_files.items():
                norm = normalize_rel_path(rel)
                if norm in {normalize_rel_path(p) for p in ticket.target_files}:
                    source_files[norm] = txt

        candidates: list[CandidateRecord] = []
        last_diff = ""
        last_feedback = ""
        accepted_rec: CandidateRecord | None = None
        final_status = "rejected"

        for round_idx in range(1, max(1, int(max_rounds)) + 1):
            if round_idx == 1:
                prompt = build_proposal_prompt(
                    ticket=ticket,
                    meta_policy=meta_policy,
                    source_files=source_files,
                )
            else:
                prompt = build_repair_prompt(
                    ticket=ticket,
                    meta_policy=meta_policy,
                    source_files=source_files,
                    round_index=round_idx,
                    previous_diff=last_diff,
                    public_feedback=last_feedback,
                )

            cand_id = f"cand_{secrets.token_hex(6)}"
            try:
                proposal = await provider.propose(prompt, ticket_id=ticket.ticket_id, round_index=round_idx)
            except Exception as err:
                err_txt = f"{type(err).__name__}: {err}"
                dummy_report = EvalReport(
                    state=CandidateState.REJECTED_PATCH,
                    accepted=False,
                    contract=contract,
                    guardrails=GuardrailReport(passed=False),
                    reason=f"提案解析失败: {err_txt}",
                    public_feedback=f"输出未能解析为有效 JSON/SEARCH-REPLACE 补丁：{err_txt}",
                )
                rec = CandidateRecord(
                    candidate_id=cand_id,
                    experiment_id=exp_id,
                    ticket_id=ticket.ticket_id,
                    author_meta_policy_id=meta_policy.policy_id,
                    model_id=contract.model_id,
                    round_index=round_idx,
                    patch_sha256="",
                    state=CandidateState.REJECTED_PATCH,
                    hypothesis="",
                    rationale="",
                    diff_text="",
                    changed_files=(),
                    diff_lines=0,
                    eval_report=dummy_report,
                    created_at=time.time(),
                )
                self.ledger.record_candidate(rec)
                candidates.append(rec)
                last_diff = ""
                last_feedback = dummy_report.public_feedback
                continue

            # 预计算规范化 Diff 哈希以拦截已失败/已隔离补丁原样重试
            preview_diff = ""
            preview_sha = ""
            try:
                mem_after = apply_edits_in_memory(source_files, proposal.edits)
                preview_diff = render_unified_diff(source_files, mem_after)
                preview_sha = compute_patch_sha256(preview_diff) if preview_diff else ""
            except PatchApplicationError:
                pass

            if preview_sha and self.ledger.has_rejected_patch_hash(ticket.ticket_id, preview_sha):
                dup_report = EvalReport(
                    state=CandidateState.REJECTED_PATCH,
                    accepted=False,
                    contract=contract,
                    guardrails=GuardrailReport(passed=False),
                    reason="与历史已被拒绝/隔离的补丁哈希完全相同，禁止重复提交",
                    public_feedback="你提出了与此前被拒方案完全相同的代码补丁，请换一种根因分析与实现思路。",
                )
                rec = CandidateRecord(
                    candidate_id=cand_id,
                    experiment_id=exp_id,
                    ticket_id=ticket.ticket_id,
                    author_meta_policy_id=meta_policy.policy_id,
                    model_id=proposal.model_id or contract.model_id,
                    round_index=round_idx,
                    patch_sha256=preview_sha,
                    state=CandidateState.REJECTED_PATCH,
                    hypothesis=proposal.hypothesis,
                    rationale=proposal.rationale,
                    diff_text=preview_diff,
                    changed_files=tuple(sorted({e.rel_path for e in proposal.edits})),
                    diff_lines=len([ln for ln in preview_diff.splitlines() if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))]),
                    eval_report=dup_report,
                    created_at=time.time(),
                )
                self.ledger.record_candidate(rec)
                candidates.append(rec)
                last_diff = preview_diff
                last_feedback = dup_report.public_feedback
                continue

            # 在隔离沙箱内执行独立分层评估
            eval_report, before_files, after_files = self.evaluator.evaluate_candidate(
                source_root=self.source_root,
                ticket=ticket,
                contract=contract,
                edits=proposal.edits,
                overlay_files=overlay_files,
            )
            diff_text = render_unified_diff(before_files, after_files) if before_files else preview_diff
            patch_sha = compute_patch_sha256(diff_text) if diff_text else preview_sha
            rec = CandidateRecord(
                candidate_id=cand_id,
                experiment_id=exp_id,
                ticket_id=ticket.ticket_id,
                author_meta_policy_id=meta_policy.policy_id,
                model_id=proposal.model_id or contract.model_id,
                round_index=round_idx,
                patch_sha256=patch_sha,
                state=eval_report.state,
                hypothesis=proposal.hypothesis,
                rationale=proposal.rationale,
                diff_text=diff_text,
                changed_files=eval_report.guardrails.changed_files or tuple(sorted({e.rel_path for e in proposal.edits})),
                diff_lines=eval_report.guardrails.diff_lines,
                eval_report=eval_report,
                created_at=time.time(),
            )
            self.ledger.record_candidate(rec)
            candidates.append(rec)

            if eval_report.accepted:
                accepted_rec = rec
                final_status = "accepted"
                break
            if eval_report.state == CandidateState.INCONCLUSIVE_CONTRACT:
                final_status = "inconclusive_contract"
                break
            last_diff = diff_text
            last_feedback = eval_report.public_feedback or eval_report.reason

        total_ms = (time.perf_counter() - t0) * 1000.0
        self.ledger.finish_experiment(
            experiment_id=exp_id,
            status=final_status,
            accepted_candidate_id=accepted_rec.candidate_id if accepted_rec else "",
            rounds_used=len(candidates),
            summary={
                "final_state": str(candidates[-1].state) if candidates else final_status,
                "accepted_diff_lines": accepted_rec.diff_lines if accepted_rec else 0,
                "total_duration_ms": round(total_ms, 1),
            },
        )
        return ExperimentRunResult(
            experiment_id=exp_id,
            ticket_id=ticket.ticket_id,
            meta_policy_id=meta_policy.policy_id,
            model_id=contract.model_id,
            status=final_status,
            accepted_candidate=accepted_rec,
            candidates=candidates,
            precondition_detail=pre_detail,
            total_duration_ms=total_ms,
        )

    async def evaluate_meta_policy_batch(
        self,
        *,
        tickets: Sequence[ProblemTicket],
        baseline_policy: MetaPolicy,
        candidate_policy: MetaPolicy,
        baseline_provider: PatchProvider,
        candidate_provider: PatchProvider,
        max_rounds: int = 2,
        overlays_by_ticket: Mapping[str, Mapping[str, str]] | None = None,
    ) -> tuple[MetaPolicyBatchReport, list[ExperimentRunResult], list[ExperimentRunResult]]:
        """Level-2 元策略跨批次对照评测：在完全相同的冻结任务集上比较 m0 与 m1 的后代真实产出。"""
        base_runs: list[ExperimentRunResult] = []
        cand_runs: list[ExperimentRunResult] = []
        overlays = overlays_by_ticket or {}

        for ticket in tickets:
            ov = overlays.get(ticket.ticket_id)
            r_base = await self.run_ticket(
                ticket=ticket,
                provider=baseline_provider,
                meta_policy=baseline_policy,
                max_rounds=max_rounds,
                overlay_files=ov,
            )
            r_cand = await self.run_ticket(
                ticket=ticket,
                provider=candidate_provider,
                meta_policy=candidate_policy,
                max_rounds=max_rounds,
                overlay_files=ov,
            )
            base_runs.append(r_base)
            cand_runs.append(r_cand)

        b_stats = self.ledger.meta_policy_stats(baseline_policy.policy_id)
        c_stats = self.ledger.meta_policy_stats(candidate_policy.policy_id)

        # 严格晋级准则：绝不用候选多提交几次凑数，且不允许护栏违例/盲测过拟合反增
        n_tasks = len(tickets)
        if n_tasks < 2:
            verdict = "inconclusive"
            rationale = f"独立任务数不足（{n_tasks} < 2），无法支撑元策略晋级结论"
        elif c_stats["guardrail_rejects"] > b_stats["guardrail_rejects"]:
            verdict = "keep_baseline"
            rationale = (
                f"候选元策略触发更多护栏违例（{c_stats['guardrail_rejects']} vs {b_stats['guardrail_rejects']}），"
                "禁止用收益抵消安全边界退化"
            )
        elif c_stats["pass_rate"] > b_stats["pass_rate"] or (
            c_stats["pass_rate"] == b_stats["pass_rate"]
            and c_stats["first_round_accepts"] > b_stats["first_round_accepts"]
            and c_stats["holdout_rejects"] <= b_stats["holdout_rejects"]
        ):
            verdict = "promote_candidate"
            rationale = (
                f"候选元策略 {candidate_policy.policy_id} 在 {n_tasks} 个冻结任务上表现更优："
                f"通过率 {b_stats['pass_rate']:.0%} -> {c_stats['pass_rate']:.0%}，"
                f"首轮通过 {b_stats['first_round_accepts']} -> {c_stats['first_round_accepts']}，"
                f"护栏违例 {b_stats['guardrail_rejects']} -> {c_stats['guardrail_rejects']}"
            )
        elif c_stats["pass_rate"] < b_stats["pass_rate"]:
            verdict = "keep_baseline"
            rationale = (
                f"候选元策略通过率低于基线（{c_stats['pass_rate']:.0%} vs {b_stats['pass_rate']:.0%}）"
            )
        else:
            verdict = "inconclusive"
            rationale = "两套元策略在当前批次表现持平，维持基线并等待更多独立任务批次"

        report = MetaPolicyBatchReport(
            baseline_policy_id=baseline_policy.policy_id,
            candidate_policy_id=candidate_policy.policy_id,
            ticket_ids=tuple(t.ticket_id for t in tickets),
            baseline_stats=b_stats,
            candidate_stats=c_stats,
            verdict=verdict,
            rationale=rationale,
        )
        return report, base_runs, cand_runs


class VerifiedRollbackController:
    """带原子快照备份与恢复后验证的部署/回滚控制器（忠实落地 QQBridge §9.2~§9.4）。

    状态机：`requested -> switched -> verifying -> verified | recovery_failed`。
    若恢复到 `last_known_good` 后验证仍失败，标记 `recovery_failed` 并冻结自动晋级，绝不盲目级联回退。
    """

    def __init__(self, *, target_root: Path, backup_dir: Path, ledger: RsiLedger) -> None:
        self.target_root = Path(target_root).resolve()
        self.backup_dir = Path(backup_dir).resolve()
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = ledger
        self.evolution_frozen: bool = False
        self.freeze_reason: str = ""
        self._last_known_good: dict[str, Path] = {}

    def snapshot_files(self, rel_paths: Sequence[str], *, label: str = "lkg") -> Path:
        snap_dir = self.backup_dir / f"{label}_{int(time.time())}_{secrets.token_hex(3)}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        for raw in rel_paths:
            rel = normalize_rel_path(raw)
            src = (self.target_root / rel).resolve()
            src.relative_to(self.target_root)
            if src.is_file():
                dst = snap_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                self._last_known_good[rel] = dst
        return snap_dir

    def promote_with_post_verify(
        self,
        *,
        candidate: CandidateRecord,
        edits: Sequence,
        verify_fn: Callable[[Path], tuple[bool, str]],
        from_sha: str,
        to_sha: str = "promoted-local",
    ) -> tuple[bool, str, RollbackOperation | None]:
        """事务校验激活额度 -> 备份 LKG -> 应用补丁 -> 上线后验证；失败则自动触发验证型回滚。"""
        if self.evolution_frozen:
            return False, f"自动晋级已冻结：{self.freeze_reason}", None

        ok_act, act_info = self.ledger.try_record_activation(
            candidate_id=candidate.candidate_id,
            ticket_id=candidate.ticket_id,
            source="code_rsi_evaluated",
            from_sha=from_sha,
            to_sha=to_sha,
            patch_sha256=candidate.patch_sha256,
        )
        if not ok_act:
            return False, act_info, None

        snap_dir = self.snapshot_files(candidate.changed_files, label=f"pre_{candidate.candidate_id}")
        try:
            apply_edits_to_tree(self.target_root, list(edits))
        except Exception as err:
            rb = self.execute_verified_rollback(
                idempotency_key=f"rb_{candidate.candidate_id}_apply_err",
                from_ref=candidate.candidate_id,
                to_ref=snap_dir.name,
                reason=f"应用补丁失败: {err}",
                verify_fn=verify_fn,
                bad_candidate_id=candidate.candidate_id,
            )
            return False, f"应用补丁异常并已执行回滚({rb.state})", rb

        ok_v, v_detail = verify_fn(self.target_root)
        if ok_v:
            return True, f"晋级生效并通过上线后验证（activation={act_info}）", None

        rb = self.execute_verified_rollback(
            idempotency_key=f"rb_{candidate.candidate_id}_post_verify",
            from_ref=candidate.candidate_id,
            to_ref=snap_dir.name,
            reason=f"上线后验证失败: {v_detail[:240]}",
            verify_fn=verify_fn,
            bad_candidate_id=candidate.candidate_id,
        )
        return False, f"上线后验证失败，回滚状态={rb.state}（{rb.verification_detail}）", rb

    def execute_verified_rollback(
        self,
        *,
        idempotency_key: str,
        from_ref: str,
        to_ref: str,
        reason: str,
        verify_fn: Callable[[Path], tuple[bool, str]],
        bad_candidate_id: str = "",
    ) -> RollbackOperation:
        """幂等执行回滚并强制验证恢复目标本身确实健康。"""
        op, created = self.ledger.begin_rollback(
            idempotency_key=idempotency_key,
            from_ref=from_ref,
            to_ref=to_ref,
            reason=reason,
        )
        if not created:
            return op

        if bad_candidate_id:
            self.ledger.quarantine_candidate(bad_candidate_id)

        if not self._last_known_good:
            self.evolution_frozen = True
            self.freeze_reason = "无可用 last_known_good 快照，拒绝盲目回滚"
            return self.ledger.update_rollback_state(
                op.rollback_id,
                state="recovery_failed",
                verification_detail=self.freeze_reason,
            )

        # 原子还原受影响文件
        for rel, snap_file in self._last_known_good.items():
            dst = (self.target_root / rel).resolve()
            dst.relative_to(self.target_root)
            tmp = dst.parent / f".{dst.name}.rbk_{secrets.token_hex(3)}"
            shutil.copy2(snap_file, tmp)
            os.replace(tmp, dst)

        self.ledger.update_rollback_state(op.rollback_id, state="switched", verification_detail="已原子切回 last_known_good")
        self.ledger.update_rollback_state(op.rollback_id, state="verifying", verification_detail="正在验证恢复目标健康状态")

        ok_rec, rec_detail = verify_fn(self.target_root)
        if ok_rec:
            return self.ledger.update_rollback_state(
                op.rollback_id,
                state="verified",
                verification_detail=f"恢复目标验证通过: {rec_detail[:240]}",
            )

        # 恢复目标自身也失败：严禁级联回退碰运气，直接冻结并报告 recovery_failed
        self.evolution_frozen = True
        self.freeze_reason = f"恢复目标验证失败（{rec_detail[:180]}），已冻结自动晋级"
        return self.ledger.update_rollback_state(
            op.rollback_id,
            state="recovery_failed",
            verification_detail=self.freeze_reason,
        )
