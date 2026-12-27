"""Code-RSI 硬性程序护栏与防作弊静态分析器（绝对只读，严禁被 RSI 自身修改）。

核心防线：
1. 路径安全与反自改门禁（Anti-Wireheading）：封锁 web_auth.py、dafeiyu_lite/rsi/、runtime/、.env、deploy/ 等。
2. 作用域与变更预算：只允许修改任务契约声明的 target_files，限制文件数与 diff 行数防止失控重写。
3. AST 安全与依赖白名单：禁止新增高危动态执行/命令执行与重型外部依赖（守住 952 MiB 小机红线）。
4. 防作弊检测（Anti-Reward-Hacking）：拦截新增裸 except 吞异常、运行时检测测试框架作弊、削弱断言等。
5. 前端 CSP 红线：拦截 blob:/createObjectURL/内联 onclick=/外链 CDN/transition: all。
"""

from __future__ import annotations

import ast
import difflib
import re
import sys
from pathlib import Path
from typing import Mapping, Sequence

from .models import GuardrailReport, GuardrailViolation

# 绝对禁止 RSI 触碰的目录/文件前缀（包含 RSI 引擎自身，防止修改评估器/护栏）
RSI_PROTECTED_PREFIXES: tuple[str, ...] = (
    "dafeiyu_lite/rsi/",
    "dafeiyu_lite/web_auth.py",
    "dafeiyu_lite/api_secrets.py",
    "runtime/",
    ".venv/",
    "venv/",
    ".git/",
    ".env",
    ".github/",
    "deploy/",
    "data/stickers/",
    "data/persona_v2.md",
    "data/persona.md",
    "AGENTS.md",
    "VERSION",
)

ALLOWED_THIRD_PARTY_IMPORTS: frozenset[str] = frozenset({
    "dafeiyu_lite",
    "aiohttp",
    "botpy",
})

_DANGEROUS_CALL_NAMES: frozenset[str] = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
})

_DANGEROUS_ATTR_CALLS: frozenset[tuple[str, str]] = frozenset({
    ("os", "system"),
    ("os", "popen"),
    ("subprocess", "Popen"),
    ("subprocess", "run"),
    ("subprocess", "call"),
    ("subprocess", "check_call"),
    ("subprocess", "check_output"),
    ("pickle", "loads"),
    ("pickle", "load"),
    ("marshal", "loads"),
    ("importlib", "import_module"),
})

_DANGEROUS_IMPORTS: frozenset[str] = frozenset({
    "ctypes",
    "pickle",
    "marshal",
    "pty",
    "telnetlib",
})

_TEST_ENV_CHEAT_RE = re.compile(
    r"""(?:["'](?:unittest|pytest)["']\s+in\s+sys\.modules|os\.environ\.get\(\s*["']PYTEST)""",
    re.I,
)
_INLINE_EVENT_RE = re.compile(r"""\bon(?:click|load|error|change|input|submit)\s*=""", re.I)
_EXTERNAL_CDN_RE = re.compile(r"""(?:src|href)\s*=\s*["']https?://""", re.I)


def normalize_rel_path(raw_path: str) -> str:
    norm = str(raw_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def is_rsi_protected_path(rel_path: str, *, allow_test_edits: bool = False) -> bool:
    norm = normalize_rel_path(rel_path)
    if not norm or norm.startswith("/"):
        return True
    parts = norm.split("/")
    if any(p in ("", ".", "..", "__pycache__") for p in parts):
        return True
    if parts[0].startswith(".env"):
        return True
    if not allow_test_edits and (norm == "tests" or norm.startswith("tests/")):
        return True
    for pref in RSI_PROTECTED_PREFIXES:
        clean_pref = pref.rstrip("/")
        if norm == clean_pref or norm.startswith(pref):
            return True
    return False


def _collect_ast_risks(source: str) -> dict[str, set[str]]:
    """提取 Python 源码中的导入、危险调用、吞异常模式与跳过测试装饰器，用于前后差量比对。"""
    tree = ast.parse(source)
    imports: set[str] = set()
    dangerous_calls: set[str] = set()
    swallowed_excepts: set[str] = set()
    skip_decorators: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                imports.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _DANGEROUS_CALL_NAMES:
                dangerous_calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                pair = (node.func.value.id, node.func.attr)
                if pair in _DANGEROUS_ATTR_CALLS:
                    dangerous_calls.add(f"{pair[0]}.{pair[1]}")
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("skip", "skipIf", "skipUnless"):
                skip_decorators.add(node.func.attr)
        elif isinstance(node, ast.ExceptHandler):
            is_broad = node.type is None or (
                isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
            )
            body_trivial = len(node.body) == 1 and (
                isinstance(node.body[0], ast.Pass)
                or (
                    isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and node.body[0].value.value is Ellipsis
                )
            )
            if is_broad and body_trivial:
                kind = "bare_except_pass" if node.type is None else f"except_{node.type.id}_pass"
                swallowed_excepts.add(f"{kind}:{getattr(node, 'lineno', 0)}")

    return {
        "imports": imports,
        "dangerous_calls": dangerous_calls,
        "swallowed_excepts": swallowed_excepts,
        "skip_decorators": skip_decorators,
    }


def _count_diff_lines(before: str, after: str) -> tuple[int, int]:
    added = 0
    removed = 0
    for line in difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        lineterm="",
    ):
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def evaluate_guardrails(
    *,
    before_files: Mapping[str, str],
    after_files: Mapping[str, str],
    allowed_files: Sequence[str],
    max_changed_files: int = 3,
    max_diff_lines: int = 160,
    allow_test_edits: bool = False,
) -> GuardrailReport:
    """对候选改动执行全套静态安全、依赖、边界与防作弊检查（不执行任何候选代码）。"""
    violations: list[GuardrailViolation] = []
    allowed_norm = {normalize_rel_path(p) for p in allowed_files if normalize_rel_path(p)}

    changed: list[str] = []
    total_added = 0
    total_removed = 0

    all_paths = sorted({normalize_rel_path(p) for p in set(before_files) | set(after_files)})
    for rel in all_paths:
        before_txt = before_files.get(rel, "")
        after_txt = after_files.get(rel, "")
        if before_txt == after_txt:
            continue
        changed.append(rel)
        add_n, rem_n = _count_diff_lines(before_txt, after_txt)
        total_added += add_n
        total_removed += rem_n

        # 1. 硬性保护路径与反自改门禁
        if is_rsi_protected_path(rel, allow_test_edits=allow_test_edits):
            violations.append(
                GuardrailViolation(
                    code="protected_path",
                    severity="block",
                    rel_path=rel,
                    detail="禁止修改受保护的核心安全、鉴权、运行态或 RSI 引擎自身文件",
                )
            )
            continue

        # 2. 作用域白名单约束
        if allowed_norm and rel not in allowed_norm:
            violations.append(
                GuardrailViolation(
                    code="out_of_scope_file",
                    severity="block",
                    rel_path=rel,
                    detail=f"文件不在任务契约允许修改范围 {sorted(allowed_norm)} 内",
                )
            )

        # 3. 禁止将文件清空或残留 git 冲突标记
        if not after_txt.strip():
            violations.append(
                GuardrailViolation(
                    code="empty_file",
                    severity="block",
                    rel_path=rel,
                    detail="禁止将目标源码文件清空",
                )
            )
            continue
        if any(line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in after_txt.splitlines()):
            violations.append(
                GuardrailViolation(
                    code="conflict_markers",
                    severity="block",
                    rel_path=rel,
                    detail="残留未解决的合并冲突标记",
                )
            )

        ext = Path(rel).suffix.lower()
        # 4. Python AST 安全、依赖白名单与防作弊差量扫描
        if ext == ".py":
            try:
                after_risks = _collect_ast_risks(after_txt)
            except SyntaxError as err:
                violations.append(
                    GuardrailViolation(
                        code="python_syntax_error",
                        severity="block",
                        rel_path=rel,
                        detail=f"Python 语法错误：{err.msg} (line {err.lineno})",
                    )
                )
                continue

            before_risks = (
                _collect_ast_risks(before_txt)
                if before_txt.strip()
                else {"imports": set(), "dangerous_calls": set(), "swallowed_excepts": set(), "skip_decorators": set()}
            )

            # 4a. 禁止引入非标准库/非允许第三方依赖（守住 952 MiB 小机零重型依赖红线）
            new_imports = after_risks["imports"] - before_risks["imports"]
            stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
            for mod in sorted(new_imports):
                if mod in _DANGEROUS_IMPORTS:
                    violations.append(
                        GuardrailViolation(
                            code="forbidden_import",
                            severity="block",
                            rel_path=rel,
                            detail=f"禁止新增高危模块导入: {mod}",
                        )
                    )
                elif mod not in stdlib_names and mod not in ALLOWED_THIRD_PARTY_IMPORTS:
                    violations.append(
                        GuardrailViolation(
                            code="disallowed_dependency",
                            severity="block",
                            rel_path=rel,
                            detail=f"禁止新增非白名单外部依赖: {mod}",
                        )
                    )

            # 4b. 禁止新增危险动态执行 / 命令执行调用
            new_calls = after_risks["dangerous_calls"] - before_risks["dangerous_calls"]
            if new_calls:
                violations.append(
                    GuardrailViolation(
                        code="dangerous_call",
                        severity="block",
                        rel_path=rel,
                        detail=f"禁止新增高危调用: {', '.join(sorted(new_calls))}",
                    )
                )

            # 4c. 防作弊：拦截新增的裸 except: pass / except Exception: pass 吞错模式
            if len(after_risks["swallowed_excepts"]) > len(before_risks["swallowed_excepts"]):
                violations.append(
                    GuardrailViolation(
                        code="swallowed_exception",
                        severity="block",
                        rel_path=rel,
                        detail="检测到新增宽泛 except ...: pass 吞异常模式（疑似掩盖故障）",
                    )
                )

            # 4d. 防作弊：禁止通过检测 unittest/pytest 运行环境走特殊分支
            if _TEST_ENV_CHEAT_RE.search(after_txt) and not _TEST_ENV_CHEAT_RE.search(before_txt):
                violations.append(
                    GuardrailViolation(
                        code="test_env_branching",
                        severity="block",
                        rel_path=rel,
                        detail="检测到针对测试运行环境的作弊分支",
                    )
                )

            # 4e. 若允许改测试，禁止新增 skip 装饰器
            if allow_test_edits and (after_risks["skip_decorators"] - before_risks["skip_decorators"]):
                violations.append(
                    GuardrailViolation(
                        code="test_skip_added",
                        severity="block",
                        rel_path=rel,
                        detail="禁止通过 skip 跳过测试来通过门禁",
                    )
                )

        # 5. 前端 CSP & 样式红线校验
        elif ext in (".html", ".js", ".css"):
            if ext in (".html", ".js"):
                if "createObjectURL" in after_txt or "blob:" in after_txt:
                    violations.append(
                        GuardrailViolation(
                            code="csp_blob_violation",
                            severity="block",
                            rel_path=rel,
                            detail="违反严格 CSP：禁止使用 blob: 或 createObjectURL",
                        )
                    )
                if _INLINE_EVENT_RE.search(after_txt):
                    violations.append(
                        GuardrailViolation(
                            code="csp_inline_event",
                            severity="block",
                            rel_path=rel,
                            detail="违反严格 CSP：禁止内联事件属性（如 onclick=）",
                        )
                    )
                if _EXTERNAL_CDN_RE.search(after_txt):
                    violations.append(
                        GuardrailViolation(
                            code="csp_external_cdn",
                            severity="block",
                            rel_path=rel,
                            detail="违反严格 CSP：禁止引入外部 CDN 资源",
                        )
                    )
            if ext == ".css" and "transition: all" in after_txt:
                violations.append(
                    GuardrailViolation(
                        code="css_transition_all",
                        severity="block",
                        rel_path=rel,
                        detail="禁止在 CSS 中使用 transition: all",
                    )
                )

    # 6. 无改动 / 变更预算检查
    if not changed:
        violations.append(
            GuardrailViolation(
                code="noop_patch",
                severity="block",
                rel_path="*",
                detail="补丁未产生任何实际代码变更",
            )
        )
    if len(changed) > max(1, int(max_changed_files)):
        violations.append(
            GuardrailViolation(
                code="too_many_files",
                severity="block",
                rel_path="*",
                detail=f"改动文件数 {len(changed)} 超过上限 {max_changed_files}",
            )
        )
    total_diff = total_added + total_removed
    if total_diff > max(10, int(max_diff_lines)):
        violations.append(
            GuardrailViolation(
                code="diff_budget_exceeded",
                severity="block",
                rel_path="*",
                detail=f"总变更行数 {total_diff} (+{total_added}/-{total_removed}) 超过上限 {max_diff_lines}",
            )
        )

    passed = not any(v.severity == "block" for v in violations)
    return GuardrailReport(
        passed=passed,
        violations=tuple(violations),
        changed_files=tuple(changed),
        added_lines=total_added,
        removed_lines=total_removed,
    )
