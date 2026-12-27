"""dafeiyu-lite 实验性代码级自我改进引擎（Code-Level RSI Lab）。

继承 QQBridge Prompt-RSI 的核心工程纪律（契约锁定、独立评估、不可变归因、事务账本与恢复验证），
将其升级为面向 Python 源码的隔离沙箱自修、性能优化与 Level-2 元策略实验框架。
"""

from __future__ import annotations

from .models import (
    CONTRACT_VERSION,
    BenchmarkComparison,
    CandidateRecord,
    CandidateState,
    EnvironmentContract,
    EvalReport,
    GuardrailReport,
    GuardrailViolation,
    MetaPolicy,
    PatchEdit,
    PatchProposal,
    ProblemTicket,
    RollbackOperation,
)
from .guardrails import RSI_PROTECTED_PREFIXES, evaluate_guardrails, is_rsi_protected_path
from .patcher import apply_edits_to_tree, compute_patch_sha256, parse_patch_proposal, render_unified_diff
from .sandbox import SandboxWorkspace
from .evaluator import CodeEvaluator
from .ledger import RsiLedger
from .proposer import (
    BUILTIN_META_POLICIES,
    CallablePatchProvider,
    PatchProvider,
    ReplayPatchProvider,
    build_proposal_prompt,
    build_repair_prompt,
)
from .engine import CodeRsiEngine, MetaPolicyBatchReport, VerifiedRollbackController
from .diagnostics import DiagnosticFinding, scan_codebase_diagnostics

__all__ = [
    "BUILTIN_META_POLICIES",
    "BenchmarkComparison",
    "CONTRACT_VERSION",
    "CallablePatchProvider",
    "CandidateRecord",
    "CandidateState",
    "CodeEvaluator",
    "CodeRsiEngine",
    "DiagnosticFinding",
    "EnvironmentContract",
    "EvalReport",
    "GuardrailReport",
    "GuardrailViolation",
    "MetaPolicy",
    "MetaPolicyBatchReport",
    "PatchEdit",
    "PatchProposal",
    "PatchProvider",
    "ProblemTicket",
    "RSI_PROTECTED_PREFIXES",
    "ReplayPatchProvider",
    "RollbackOperation",
    "RsiLedger",
    "SandboxWorkspace",
    "VerifiedRollbackController",
    "apply_edits_to_tree",
    "build_proposal_prompt",
    "build_repair_prompt",
    "compute_patch_sha256",
    "evaluate_guardrails",
    "is_rsi_protected_path",
    "parse_patch_proposal",
    "render_unified_diff",
    "scan_codebase_diagnostics",
]
