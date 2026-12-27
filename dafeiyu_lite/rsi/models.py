"""Code-RSI 不可变数据模型与状态机定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

CONTRACT_VERSION = 1


class CandidateState(StrEnum):
    """候选补丁全生命周期终态与中间态（禁止跳过门禁直接晋级）。"""

    PROPOSED = "proposed"
    GUARDED = "guarded"
    EVALUATING = "evaluating"
    ACCEPTED = "accepted"
    REJECTED_PATCH = "rejected_patch"
    REJECTED_GUARDRAIL = "rejected_guardrail"
    REJECTED_SYNTAX = "rejected_syntax"
    REJECTED_TARGET = "rejected_target"
    REJECTED_REGRESSION = "rejected_regression"
    REJECTED_HOLDOUT = "rejected_holdout"
    REJECTED_BENCHMARK = "rejected_benchmark"
    INCONCLUSIVE_CONTRACT = "inconclusive_contract"
    INCONCLUSIVE_BUDGET = "inconclusive_budget"
    QUARANTINED = "quarantined"


@dataclass(frozen=True, slots=True)
class PatchEdit:
    """单个精确代码编辑单元（默认采用 SEARCH/REPLACE，最小化上下文偏移）。"""

    rel_path: str
    search: str
    replace: str
    mode: str = "search_replace"  # "search_replace" | "full_file"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PatchProposal:
    """模型生成的结构化补丁提案（提案者不具备自审权限）。"""

    hypothesis: str
    rationale: str
    edits: tuple[PatchEdit, ...]
    model_id: str = ""
    raw_output: str = ""
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis": self.hypothesis,
            "rationale": self.rationale,
            "edits": [e.to_dict() for e in self.edits],
            "model_id": self.model_id,
            "latency_ms": round(self.latency_ms, 1),
        }


@dataclass(frozen=True, slots=True)
class EnvironmentContract:
    """不可变评测环境契约（继承 QQBridge 教训：环境/基线/模型失配即判 inconclusive_contract）。"""

    task_id: str
    base_sha: str
    python_version: str
    model_id: str
    meta_policy_id: str
    allowed_files: tuple[str, ...]
    contract_version: int = CONTRACT_VERSION

    def validate(self) -> str:
        """返回空串表示合法；非空串为具体契约违背原因。"""
        if self.contract_version != CONTRACT_VERSION:
            return f"contract_version_mismatch:{self.contract_version}!={CONTRACT_VERSION}"
        for field_name in ("task_id", "base_sha", "python_version", "model_id", "meta_policy_id"):
            val = str(getattr(self, field_name) or "").strip()
            if not val or val.lower() in ("unknown", "unreported"):
                return f"contract_missing_or_unknown:{field_name}"
        if not self.allowed_files:
            return "contract_empty_allowed_files"
        return ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ProblemTicket:
    """待实验的单个代码修复/优化任务单（严格分离公开复现与盲测 Holdout）。"""

    ticket_id: str
    category: str  # "bugfix" | "optimization" | "hardening"
    title: str
    description: str
    target_files: tuple[str, ...]
    evidence: str = ""
    repro_test_code: str = ""
    holdout_test_code: str = ""
    benchmark_code: str = ""
    min_speedup_ratio: float = 1.0
    regression_tests: tuple[str, ...] = ()
    require_baseline_fail: bool = True
    max_changed_files: int = 3
    max_diff_lines: int = 160
    allow_test_edits: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "category": self.category,
            "title": self.title,
            "description": self.description,
            "target_files": list(self.target_files),
            "evidence": self.evidence,
            "has_repro_test": bool(self.repro_test_code.strip()),
            "has_holdout_test": bool(self.holdout_test_code.strip()),
            "has_benchmark": bool(self.benchmark_code.strip()),
            "min_speedup_ratio": self.min_speedup_ratio,
            "regression_tests": list(self.regression_tests),
            "require_baseline_fail": self.require_baseline_fail,
            "max_changed_files": self.max_changed_files,
            "max_diff_lines": self.max_diff_lines,
        }


@dataclass(frozen=True, slots=True)
class GuardrailViolation:
    """单条确定性程序护栏违例记录。"""

    code: str
    severity: str  # "block" | "warn"
    rel_path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class GuardrailReport:
    """代码执行前的静态安全、边界与防作弊护栏报告。"""

    passed: bool
    violations: tuple[GuardrailViolation, ...] = ()
    changed_files: tuple[str, ...] = ()
    added_lines: int = 0
    removed_lines: int = 0

    @property
    def diff_lines(self) -> int:
        return self.added_lines + self.removed_lines

    def blocking_summary(self) -> str:
        blocks = [v for v in self.violations if v.severity == "block"]
        if not blocks:
            return ""
        return "; ".join(f"[{v.code}] {v.rel_path}: {v.detail}" for v in blocks[:8])

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "changed_files": list(self.changed_files),
            "added_lines": self.added_lines,
            "removed_lines": self.removed_lines,
            "diff_lines": self.diff_lines,
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass(frozen=True, slots=True)
class BenchmarkComparison:
    """基线 vs 候选成对微基准测试结果（同一进程/环境交错采样）。"""

    trials: int
    baseline_median_ms: float
    candidate_median_ms: float
    baseline_p95_ms: float
    candidate_p95_ms: float
    speedup_ratio: float
    min_required_ratio: float
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class GateResult:
    """单一验证门禁结果。"""

    name: str
    passed: bool
    duration_ms: float = 0.0
    summary: str = ""
    public_diagnostic: str = ""  # 仅存放允许回传给 Proposer 的脱敏诊断（不含 Holdout 细节）

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class EvalReport:
    """独立评估器产出的完整分层结论（禁止用单一综合分掩盖硬性退化）。"""

    state: CandidateState
    accepted: bool
    contract: EnvironmentContract
    guardrails: GuardrailReport
    gates: tuple[GateResult, ...] = ()
    benchmark: BenchmarkComparison | None = None
    reason: str = ""
    public_feedback: str = ""
    total_duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": str(self.state),
            "accepted": self.accepted,
            "reason": self.reason,
            "contract": self.contract.to_dict(),
            "guardrails": self.guardrails.to_dict(),
            "gates": [g.to_dict() for g in self.gates],
            "benchmark": self.benchmark.to_dict() if self.benchmark else None,
            "total_duration_ms": round(self.total_duration_ms, 1),
        }


@dataclass(frozen=True, slots=True)
class MetaPolicy:
    """Level-2 元策略：决定如何组织上下文、诊断假设与代码补丁格式。"""

    policy_id: str
    version: int
    name: str
    system_instructions: str
    repair_instructions: str
    parent_id: str = ""
    status: str = "active"  # "active" | "candidate" | "quarantined"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CandidateRecord:
    """落盘账本的不可变候选补丁快照。"""

    candidate_id: str
    experiment_id: str
    ticket_id: str
    author_meta_policy_id: str
    model_id: str
    round_index: int
    patch_sha256: str
    state: CandidateState
    hypothesis: str
    rationale: str
    diff_text: str
    changed_files: tuple[str, ...]
    diff_lines: int
    eval_report: EvalReport | None = None
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "experiment_id": self.experiment_id,
            "ticket_id": self.ticket_id,
            "author_meta_policy_id": self.author_meta_policy_id,
            "model_id": self.model_id,
            "round_index": self.round_index,
            "patch_sha256": self.patch_sha256,
            "state": str(self.state),
            "hypothesis": self.hypothesis,
            "rationale": self.rationale,
            "changed_files": list(self.changed_files),
            "diff_lines": self.diff_lines,
            "eval_report": self.eval_report.to_dict() if self.eval_report else None,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class RollbackOperation:
    """可追踪且带恢复后验证的回滚记录（对应 QQBridge §9.3~9.4）。"""

    rollback_id: str
    idempotency_key: str
    from_ref: str
    to_ref: str
    reason: str
    state: str  # "requested" | "switched" | "verifying" | "verified" | "recovery_failed"
    verification_detail: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
