"""确定性代码体检与 RSI 问题单自动发现器（零模型调用、纯 AST 静态分析）。

自动扫描 `dafeiyu_lite/` 源码中的真实工程改进点，产出可追溯证据的结构化发现，
用于驱动「发现 -> 契约化任务单 -> 模型自主修复/优化 -> 独立沙箱验证」的完整 RSI 闭环。
"""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from .guardrails import is_rsi_protected_path, normalize_rel_path

_REGEX_FUNCS = frozenset({"search", "match", "fullmatch", "findall", "finditer", "sub", "split"})


@dataclass(frozen=True, slots=True)
class DiagnosticFinding:
    """单条确定性代码体检发现。"""

    finding_id: str
    category: str  # "bugfix" | "optimization" | "hardening"
    severity: str  # "high" | "medium" | "low"
    rel_path: str
    lineno: int
    symbol: str
    rule: str
    summary: str

    def to_dict(self) -> dict:
        return asdict(self)


def _iter_python_sources(repo_root: Path, *, include_dirs: Iterable[str] = ("dafeiyu_lite",)) -> list[tuple[str, Path]]:
    root = Path(repo_root).resolve()
    items: list[tuple[str, Path]] = []
    for sub in include_dirs:
        base = root / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            rel = normalize_rel_path(p.relative_to(root).as_posix())
            if is_rsi_protected_path(rel):
                continue
            items.append((rel, p))
    return items


def _function_has_isfinite(func_node: ast.AST) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Attribute) and node.attr == "isfinite":
            return True
        if isinstance(node, ast.Name) and node.id == "isfinite":
            return True
    return False


def scan_codebase_diagnostics(
    repo_root: Path,
    *,
    include_dirs: Iterable[str] = ("dafeiyu_lite",),
) -> list[DiagnosticFinding]:
    """扫描仓库非受保护 Python 模块，返回按严重度排序的真实静态工程信号。"""
    findings: list[DiagnosticFinding] = []
    seq = 0

    for rel, abs_path in _iter_python_sources(repo_root, include_dirs=include_dirs):
        try:
            src = abs_path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=rel)
        except (OSError, SyntaxError):
            continue

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            func_name = node.name
            has_isfinite = _function_has_isfinite(node)

            uncompiled_regex_lines: list[int] = []
            float_parse_lines: list[int] = []
            unpack_in_loop_lines: list[int] = []

            # 1. 检测函数体内直接调用 re.<func>(<string_literal>, ...) 的热路径未预编译正则
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "re"
                    and sub.func.attr in _REGEX_FUNCS
                    and sub.args
                    and isinstance(sub.args[0], ast.Constant)
                    and isinstance(sub.args[0].value, str)
                ):
                    uncompiled_regex_lines.append(getattr(sub, "lineno", node.lineno))

                # 2. 检测解析外部字符串的 float(x) 缺少 math.isfinite 防护（如 NaN/Inf 注入）
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "float"
                    and sub.args
                    and not has_isfinite
                    and any(k in func_name.lower() for k in ("parse", "retry", "timeout", "score", "rate", "quota"))
                ):
                    float_parse_lines.append(getattr(sub, "lineno", node.lineno))

                # 3. 检测循环内重复调用 unpack_vector 导致逐行拷贝分配
                if isinstance(sub, (ast.For, ast.AsyncFor, ast.ListComp, ast.GeneratorExp)):
                    for inner in ast.walk(sub):
                        if (
                            isinstance(inner, ast.Call)
                            and isinstance(inner.func, ast.Name)
                            and inner.func.id == "unpack_vector"
                        ):
                            unpack_in_loop_lines.append(getattr(inner, "lineno", node.lineno))

            if float_parse_lines:
                seq += 1
                findings.append(
                    DiagnosticFinding(
                        finding_id=f"diag_{seq:03d}",
                        category="bugfix",
                        severity="high",
                        rel_path=rel,
                        lineno=float_parse_lines[0],
                        symbol=func_name,
                        rule="float_parse_missing_isfinite",
                        summary=f"函数 `{func_name}` 解析外部浮点值时缺少 `math.isfinite` 校验，输入 NaN/Inf 可能导致异常限流或边界失效",
                    )
                )

            if unpack_in_loop_lines:
                seq += 1
                findings.append(
                    DiagnosticFinding(
                        finding_id=f"diag_{seq:03d}",
                        category="optimization",
                        severity="medium",
                        rel_path=rel,
                        lineno=unpack_in_loop_lines[0],
                        symbol=func_name,
                        rule="loop_vector_unpack_copy",
                        summary=f"函数 `{func_name}` 在循环内逐行调用 `unpack_vector` 触发 array('f') 拷贝分配，可优化为零拷贝 memoryview.cast('f') 路径",
                    )
                )

            if len(uncompiled_regex_lines) >= 2 or (
                len(uncompiled_regex_lines) == 1
                and any(k in func_name.lower() for k in ("normalize", "bigram", "detail", "token", "extract", "clean", "condense"))
            ):
                seq += 1
                findings.append(
                    DiagnosticFinding(
                        finding_id=f"diag_{seq:03d}",
                        category="optimization",
                        severity="medium",
                        rel_path=rel,
                        lineno=uncompiled_regex_lines[0],
                        symbol=func_name,
                        rule="uncompiled_regex_in_hot_function",
                        summary=f"高频函数 `{func_name}` 内存在 {len(uncompiled_regex_lines)} 处未预编译字面量正则，可提升为模块级 `re.compile` 常量",
                    )
                )

    sev_rank = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (sev_rank.get(f.severity, 9), f.rel_path, f.lineno))
    return findings
