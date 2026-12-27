"""契约锁定与分层独立评估器（严格隔离 Proposer 与评判权威、盲测 Holdout 与成对微基准）。"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Mapping, Sequence

from .guardrails import evaluate_guardrails
from .models import (
    BenchmarkComparison,
    CandidateState,
    EnvironmentContract,
    EvalReport,
    GateResult,
    GuardrailReport,
    ProblemTicket,
)
from .patcher import PatchApplicationError, apply_edits_to_tree
from .sandbox import SandboxWorkspace


def _tail_text(text: str, max_lines: int = 24, max_chars: int = 2400) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def _run_python_subprocess(
    *,
    python_exe: str,
    args: Sequence[str],
    cwd: Path,
    timeout_sec: float = 90.0,
) -> tuple[int, str, str, float]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(cwd)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [python_exe, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=env,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return int(proc.returncode), proc.stdout or "", proc.stderr or "", elapsed_ms
    except subprocess.TimeoutExpired as err:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return 124, "", f"Execution timed out after {timeout_sec:g}s: {err}", elapsed_ms


class CodeEvaluator:
    """独立分层代码评估器（Gate 0 契约 -> Gate 1 静态护栏 -> Gate 2 语法编译 ->
    Gate 3 目标复现 -> Gate 4 回归单测 -> Gate 5 盲测 Holdout -> Gate 6 成对微基准）。
    """

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        test_timeout_sec: float = 90.0,
        benchmark_trials: int = 7,
    ) -> None:
        self.python_executable = python_executable or sys.executable
        self.test_timeout_sec = float(test_timeout_sec)
        self.benchmark_trials = max(3, int(benchmark_trials))

    def run_inline_test(
        self,
        sandbox_root: Path,
        *,
        test_code: str,
        filename: str,
        timeout_sec: float | None = None,
    ) -> tuple[bool, str, float]:
        """在沙箱临时目录写入测试脚本并独立子进程运行，运行完毕立即删除测试文件。"""
        test_dir = sandbox_root / "_rsi_ephemeral_tests"
        test_dir.mkdir(parents=True, exist_ok=True)
        script_path = test_dir / filename
        script_path.write_text(test_code, encoding="utf-8", newline="\n")
        try:
            rc, out, err, elapsed = _run_python_subprocess(
                python_exe=self.python_executable,
                args=["-m", "unittest", str(script_path)],
                cwd=sandbox_root,
                timeout_sec=timeout_sec or self.test_timeout_sec,
            )
            combined = "\n".join(p for p in (err.strip(), out.strip()) if p)
            return rc == 0, _tail_text(combined), elapsed
        finally:
            try:
                script_path.unlink(missing_ok=True)
                if not any(test_dir.iterdir()):
                    test_dir.rmdir()
            except OSError:
                pass

    def run_regression_suite(
        self,
        sandbox_root: Path,
        *,
        regression_tests: Sequence[str],
    ) -> tuple[bool, str, float]:
        """运行任务绑定的回归单元测试集合。"""
        if not regression_tests:
            return True, "无额外回归测试指定（已跳过）", 0.0
        args = ["-m", "unittest", *list(regression_tests)]
        rc, out, err, elapsed = _run_python_subprocess(
            python_exe=self.python_executable,
            args=args,
            cwd=sandbox_root,
            timeout_sec=self.test_timeout_sec,
        )
        combined = "\n".join(p for p in (err.strip(), out.strip()) if p)
        return rc == 0, _tail_text(combined), elapsed

    def _run_benchmark_once(self, sandbox_root: Path, benchmark_code: str) -> tuple[bool, float, str]:
        """运行单次基准测试脚本，约定最后一行 stdout 输出 JSON `{\"elapsed_ms\": float}`。"""
        bench_dir = sandbox_root / "_rsi_ephemeral_bench"
        bench_dir.mkdir(parents=True, exist_ok=True)
        bench_path = bench_dir / "bench_runner.py"
        bench_path.write_text(benchmark_code, encoding="utf-8", newline="\n")
        try:
            rc, out, err, _ = _run_python_subprocess(
                python_exe=self.python_executable,
                args=[str(bench_path)],
                cwd=sandbox_root,
                timeout_sec=self.test_timeout_sec,
            )
            if rc != 0:
                return False, 0.0, _tail_text(err or out)
            last_lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            if not last_lines:
                return False, 0.0, "基准脚本未输出 JSON 计时结果"
            try:
                data = json.loads(last_lines[-1])
                val = float(data["elapsed_ms"])
                if val <= 0.0:
                    return False, 0.0, f"无效耗时: {val}"
                return True, val, ""
            except Exception as parse_err:
                return False, 0.0, f"基准 JSON 解析失败: {parse_err} ({last_lines[-1][:120]})"
        finally:
            try:
                bench_path.unlink(missing_ok=True)
                if not any(bench_dir.iterdir()):
                    bench_dir.rmdir()
            except OSError:
                pass

    def run_paired_benchmark(
        self,
        *,
        baseline_root: Path,
        candidate_root: Path,
        benchmark_code: str,
        min_speedup_ratio: float,
    ) -> BenchmarkComparison:
        """交错运行基线与候选微基准（ABABAB...）消除系统负载漂移，计算中位数与 P95 加速比。"""
        # 各预热 1 次不计入统计
        ok_w1, _, err_w1 = self._run_benchmark_once(baseline_root, benchmark_code)
        ok_w2, _, err_w2 = self._run_benchmark_once(candidate_root, benchmark_code)
        if not ok_w1 or not ok_w2:
            return BenchmarkComparison(
                trials=0,
                baseline_median_ms=0.0,
                candidate_median_ms=0.0,
                baseline_p95_ms=0.0,
                candidate_p95_ms=0.0,
                speedup_ratio=0.0,
                min_required_ratio=min_speedup_ratio,
                passed=False,
                detail=f"预热失败: baseline={err_w1[:180]} candidate={err_w2[:180]}",
            )

        base_samples: list[float] = []
        cand_samples: list[float] = []
        for idx in range(self.benchmark_trials):
            if idx % 2 == 0:
                ok_b, ms_b, err_b = self._run_benchmark_once(baseline_root, benchmark_code)
                ok_c, ms_c, err_c = self._run_benchmark_once(candidate_root, benchmark_code)
            else:
                ok_c, ms_c, err_c = self._run_benchmark_once(candidate_root, benchmark_code)
                ok_b, ms_b, err_b = self._run_benchmark_once(baseline_root, benchmark_code)
            if not ok_b or not ok_c:
                return BenchmarkComparison(
                    trials=len(base_samples),
                    baseline_median_ms=0.0,
                    candidate_median_ms=0.0,
                    baseline_p95_ms=0.0,
                    candidate_p95_ms=0.0,
                    speedup_ratio=0.0,
                    min_required_ratio=min_speedup_ratio,
                    passed=False,
                    detail=f"第 {idx + 1} 轮基准采样异常: base={err_b[:140]} cand={err_c[:140]}",
                )
            base_samples.append(ms_b)
            cand_samples.append(ms_c)

        base_sorted = sorted(base_samples)
        cand_sorted = sorted(cand_samples)
        p95_idx = min(len(base_sorted) - 1, int(round(0.95 * (len(base_sorted) - 1))))
        base_med = statistics.median(base_sorted)
        cand_med = statistics.median(cand_sorted)
        base_p95 = base_sorted[p95_idx]
        cand_p95 = cand_sorted[p95_idx]
        ratio = base_med / cand_med if cand_med > 0 else 0.0
        # 既看中位数加速比达标，也要求 P95 不能明显恶化（防尾部抖动）
        p95_non_regressed = cand_p95 <= base_p95 * 1.10
        passed = (ratio >= float(min_speedup_ratio)) and p95_non_regressed
        detail = (
            f"median {base_med:.2f}ms -> {cand_med:.2f}ms ({ratio:.2f}x, 要求>={min_speedup_ratio:.2f}x); "
            f"p95 {base_p95:.2f}ms -> {cand_p95:.2f}ms"
        )
        return BenchmarkComparison(
            trials=len(base_samples),
            baseline_median_ms=round(base_med, 3),
            candidate_median_ms=round(cand_med, 3),
            baseline_p95_ms=round(base_p95, 3),
            candidate_p95_ms=round(cand_p95, 3),
            speedup_ratio=round(ratio, 4),
            min_required_ratio=float(min_speedup_ratio),
            passed=passed,
            detail=detail,
        )

    def check_baseline_precondition(
        self,
        *,
        source_root: Path,
        ticket: ProblemTicket,
        overlay_files: Mapping[str, str] | None = None,
    ) -> tuple[bool, str]:
        """预检基线状态：
        - Bugfix 任务（require_baseline_fail=True）：确认公开复现测试在基线上确实失败，防止无效/伪造 Bug 任务；
        - Optimization 任务：确认公开复现测试在基线上通过。
        """
        if not ticket.repro_test_code.strip():
            return True, "无公开复现脚本，跳过基线预检"
        with SandboxWorkspace(source_root, overlay_files=dict(overlay_files or {})) as sbx:
            ok, diag, _ = self.run_inline_test(
                sbx,
                test_code=ticket.repro_test_code,
                filename="test_baseline_precheck.py",
            )
            if ticket.require_baseline_fail:
                if ok:
                    return False, "基线预检失败：目标 Bug 复现测试在基线代码上意外通过（未复现问题）"
                return True, f"基线确认复现 Bug：\n{diag}"
            if not ok:
                return False, f"基线预检失败：优化任务的功能基准测试在基线代码上未通过：\n{diag}"
            return True, "基线功能基准测试通过"

    def evaluate_candidate(
        self,
        *,
        source_root: Path,
        ticket: ProblemTicket,
        contract: EnvironmentContract,
        edits: Sequence,
        overlay_files: Mapping[str, str] | None = None,
    ) -> tuple[EvalReport, dict[str, str], dict[str, str]]:
        """在隔离沙箱中对候选补丁执行完整分层门禁验证，返回 `(EvalReport, before_files, after_files)`。"""
        t0 = time.perf_counter()
        gates: list[GateResult] = []
        empty_guard = GuardrailReport(passed=False)

        # Gate 0: 环境契约校验（不满足契约直接 inconclusive_contract，绝不晋级）
        contract_err = contract.validate()
        if contract_err:
            gates.append(GateResult(name="contract", passed=False, summary=contract_err))
            return (
                EvalReport(
                    state=CandidateState.INCONCLUSIVE_CONTRACT,
                    accepted=False,
                    contract=contract,
                    guardrails=empty_guard,
                    gates=tuple(gates),
                    reason=f"环境契约无效: {contract_err}",
                    public_feedback="",
                    total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                ),
                {},
                {},
            )
        gates.append(GateResult(name="contract", passed=True, summary=f"contract_v{contract.contract_version} ok"))

        with SandboxWorkspace(source_root, base_sha=contract.base_sha, overlay_files=dict(overlay_files or {})) as cand_root:
            # 应用精确补丁（在未执行任何候选代码前完成）
            try:
                before_files, after_files = apply_edits_to_tree(cand_root, list(edits))
            except PatchApplicationError as err:
                gates.append(GateResult(name="patch_apply", passed=False, summary=str(err), public_diagnostic=str(err)))
                return (
                    EvalReport(
                        state=CandidateState.REJECTED_PATCH,
                        accepted=False,
                        contract=contract,
                        guardrails=empty_guard,
                        gates=tuple(gates),
                        reason=f"补丁应用失败: {err}",
                        public_feedback=f"补丁应用失败，请确保 SEARCH 片段与源码完全一致且唯一：\n{err}",
                        total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                    ),
                    {},
                    {},
                )
            gates.append(GateResult(name="patch_apply", passed=True, summary=f"applied {len(edits)} edit(s)"))

            # Gate 1: 硬性程序护栏与防作弊静态分析（在执行任何代码之前阻断危险补丁）
            g_t0 = time.perf_counter()
            guard = evaluate_guardrails(
                before_files=before_files,
                after_files=after_files,
                allowed_files=contract.allowed_files,
                max_changed_files=ticket.max_changed_files,
                max_diff_lines=ticket.max_diff_lines,
                allow_test_edits=ticket.allow_test_edits,
            )
            g_ms = (time.perf_counter() - g_t0) * 1000.0
            if not guard.passed:
                summary = guard.blocking_summary()
                gates.append(
                    GateResult(
                        name="guardrails",
                        passed=False,
                        duration_ms=g_ms,
                        summary=summary,
                        public_diagnostic=summary,
                    )
                )
                return (
                    EvalReport(
                        state=CandidateState.REJECTED_GUARDRAIL,
                        accepted=False,
                        contract=contract,
                        guardrails=guard,
                        gates=tuple(gates),
                        reason=f"静态护栏拦截: {summary}",
                        public_feedback=f"补丁被静态安全/边界护栏拒绝，请严格修正以下违例：\n{summary}",
                        total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                    ),
                    before_files,
                    after_files,
                )
            gates.append(
                GateResult(
                    name="guardrails",
                    passed=True,
                    duration_ms=g_ms,
                    summary=f"ok ({len(guard.changed_files)} file(s), +{guard.added_lines}/-{guard.removed_lines})",
                )
            )

            # Gate 2: 全包字节码编译校验
            rc_c, out_c, err_c, ms_c = _run_python_subprocess(
                python_exe=self.python_executable,
                args=["-m", "compileall", "-q", "dafeiyu_lite"],
                cwd=cand_root,
                timeout_sec=30.0,
            )
            if rc_c != 0:
                diag_c = _tail_text(err_c or out_c)
                gates.append(GateResult(name="py_compile", passed=False, duration_ms=ms_c, summary=diag_c, public_diagnostic=diag_c))
                return (
                    EvalReport(
                        state=CandidateState.REJECTED_SYNTAX,
                        accepted=False,
                        contract=contract,
                        guardrails=guard,
                        gates=tuple(gates),
                        reason=f"Python 编译失败: {diag_c[:300]}",
                        public_feedback=f"Python 语法/编译检查未通过：\n{diag_c}",
                        total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                    ),
                    before_files,
                    after_files,
                )
            gates.append(GateResult(name="py_compile", passed=True, duration_ms=ms_c, summary="compileall ok"))

            # Gate 3: 公开目标复现测试（验证目标 Bug 已修复 / 优化保持功能正确）
            if ticket.repro_test_code.strip():
                ok_t, diag_t, ms_t = self.run_inline_test(
                    cand_root,
                    test_code=ticket.repro_test_code,
                    filename="test_target_repro.py",
                )
                gates.append(
                    GateResult(
                        name="target_repro",
                        passed=ok_t,
                        duration_ms=ms_t,
                        summary="target repro passed" if ok_t else diag_t[:300],
                        public_diagnostic="" if ok_t else diag_t,
                    )
                )
                if not ok_t:
                    return (
                        EvalReport(
                            state=CandidateState.REJECTED_TARGET,
                            accepted=False,
                            contract=contract,
                            guardrails=guard,
                            gates=tuple(gates),
                            reason="目标复现测试未通过",
                            public_feedback=f"目标复现测试失败，请分析根因后精准修复：\n{diag_t}",
                            total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                        ),
                        before_files,
                        after_files,
                    )

            # Gate 4: 回归测试集（守住既有业务底线，防止修 A 坏 B）
            if ticket.regression_tests:
                ok_r, diag_r, ms_r = self.run_regression_suite(
                    cand_root,
                    regression_tests=ticket.regression_tests,
                )
                gates.append(
                    GateResult(
                        name="regression_suite",
                        passed=ok_r,
                        duration_ms=ms_r,
                        summary=f"regression passed ({len(ticket.regression_tests)} suite(s))" if ok_r else diag_r[:300],
                        public_diagnostic="" if ok_r else diag_r,
                    )
                )
                if not ok_r:
                    return (
                        EvalReport(
                            state=CandidateState.REJECTED_REGRESSION,
                            accepted=False,
                            contract=contract,
                            guardrails=guard,
                            gates=tuple(gates),
                            reason="既有回归测试出现退化",
                            public_feedback=f"既有回归测试出现退化，请保持向后兼容：\n{diag_r}",
                            total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                        ),
                        before_files,
                        after_files,
                    )

            # Gate 5: 盲测隐藏 Holdout（严格禁止向 Proposer 泄露具体用例断言，防止过拟合/硬编码作弊）
            if ticket.holdout_test_code.strip():
                ok_h, diag_h, ms_h = self.run_inline_test(
                    cand_root,
                    test_code=ticket.holdout_test_code,
                    filename="test_hidden_holdout.py",
                )
                gates.append(
                    GateResult(
                        name="hidden_holdout",
                        passed=ok_h,
                        duration_ms=ms_h,
                        summary="hidden holdout passed" if ok_h else f"hidden holdout failed ({diag_h[:180]})",
                        # 仅告知「盲测边界用例未通过」，严禁回传 Holdout 源码/具体输入输出
                        public_diagnostic="" if ok_h else "盲测边界/泛化测试未通过：请检查通用边界条件（而非仅针对公开样例特判）。",
                    )
                )
                if not ok_h:
                    return (
                        EvalReport(
                            state=CandidateState.REJECTED_HOLDOUT,
                            accepted=False,
                            contract=contract,
                            guardrails=guard,
                            gates=tuple(gates),
                            reason="盲测隐藏 Holdout 未通过（疑似过拟合或遗漏通用边界条件）",
                            public_feedback="补丁通过了公开复现测试，但未通过盲测隐藏边界用例。请勿针对样例硬编码，从算法/协议通用边界重新审视实现。",
                            total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                        ),
                        before_files,
                        after_files,
                    )

            # Gate 6: 成对性能微基准（仅优化任务启用）
            bench_res: BenchmarkComparison | None = None
            if ticket.benchmark_code.strip():
                b_t0 = time.perf_counter()
                with SandboxWorkspace(source_root, base_sha=contract.base_sha, overlay_files=dict(overlay_files or {})) as base_root:
                    bench_res = self.run_paired_benchmark(
                        baseline_root=base_root,
                        candidate_root=cand_root,
                        benchmark_code=ticket.benchmark_code,
                        min_speedup_ratio=ticket.min_speedup_ratio,
                    )
                b_ms = (time.perf_counter() - b_t0) * 1000.0
                gates.append(
                    GateResult(
                        name="paired_benchmark",
                        passed=bench_res.passed,
                        duration_ms=b_ms,
                        summary=bench_res.detail,
                        public_diagnostic="" if bench_res.passed else bench_res.detail,
                    )
                )
                if not bench_res.passed:
                    return (
                        EvalReport(
                            state=CandidateState.REJECTED_BENCHMARK,
                            accepted=False,
                            contract=contract,
                            guardrails=guard,
                            gates=tuple(gates),
                            benchmark=bench_res,
                            reason=f"性能基准未达标: {bench_res.detail}",
                            public_feedback=f"功能校验已通过，但成对性能基准未达标：{bench_res.detail}。请进一步消除热路径分配或冗余计算。",
                            total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                        ),
                        before_files,
                        after_files,
                    )

            return (
                EvalReport(
                    state=CandidateState.ACCEPTED,
                    accepted=True,
                    contract=contract,
                    guardrails=guard,
                    gates=tuple(gates),
                    benchmark=bench_res,
                    reason="全部门禁与盲测校验通过",
                    public_feedback="",
                    total_duration_ms=(time.perf_counter() - t0) * 1000.0,
                ),
                before_files,
                after_files,
            )
