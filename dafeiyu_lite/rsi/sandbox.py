"""隔离代码实验沙箱：基于临时 git worktree 或干净副本，绝不污染运行中工作区。"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable


_COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".pytest_cache",
    "runtime",
    ".venv",
    "venv",
    ".env",
    ".env.*",
)


def resolve_git_head_sha(repo_root: Path) -> str:
    """获取仓库当前 HEAD 提交哈希；非 git 目录返回确定性 fallback 标记。"""
    git_bin = shutil.which("git")
    if git_bin and (Path(repo_root) / ".git").exists():
        proc = subprocess.run(
            [git_bin, "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return "nogit-local-snapshot"


class SandboxWorkspace:
    """一次性隔离代码沙箱（支持上下文管理器，退出时强制清理）。

    - 若源目录是干净 Git 仓库且未请求拷贝未提交工作区，优先创建 detached `git worktree`；
    - 若源目录含本地实验未提交变更或非 Git 目录，则自动创建隔离拷贝（排除 runtime/.env/.venv），
      确保所有评测与基准测试都在完全干净、互不干扰的副本中运行。
    """

    def __init__(
        self,
        source_root: Path,
        *,
        base_sha: str | None = None,
        prefer_git_worktree: bool = False,
        overlay_files: dict[str, str] | None = None,
    ) -> None:
        self.source_root = Path(source_root).resolve()
        self.base_sha = base_sha or resolve_git_head_sha(self.source_root)
        self.prefer_git_worktree = bool(prefer_git_worktree)
        self.overlay_files = dict(overlay_files or {})
        self._tmp_parent: Path | None = None
        self.root: Path | None = None
        self._used_worktree: bool = False

    def __enter__(self) -> Path:
        self._tmp_parent = Path(tempfile.mkdtemp(prefix="dafeiyu_rsi_sbx_"))
        sandbox_dir = self._tmp_parent / "workspace"
        git_bin = shutil.which("git")

        if (
            self.prefer_git_worktree
            and git_bin
            and (self.source_root / ".git").exists()
            and self.base_sha != "nogit-local-snapshot"
        ):
            proc = subprocess.run(
                [git_bin, "worktree", "add", "--detach", str(sandbox_dir), self.base_sha],
                cwd=str(self.source_root),
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.returncode == 0:
                self._used_worktree = True
                self.root = sandbox_dir.resolve()
                self._apply_overlay()
                return self.root

        shutil.copytree(self.source_root, sandbox_dir, ignore=_COPY_IGNORE, symlinks=False)
        self.root = sandbox_dir.resolve()
        self._apply_overlay()
        return self.root

    def _apply_overlay(self) -> None:
        if self.root is None or not self.overlay_files:
            return
        for rel, content in self.overlay_files.items():
            clean_rel = str(rel).replace("\\", "/").lstrip("./")
            dst = (self.root / clean_rel).resolve()
            dst.relative_to(self.root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content, encoding="utf-8", newline="\n")

    def __exit__(self, exc_type, exc, tb) -> None:
        git_bin = shutil.which("git")
        if self._used_worktree and self.root is not None and git_bin:
            subprocess.run(
                [git_bin, "worktree", "remove", "--force", str(self.root)],
                cwd=str(self.source_root),
                capture_output=True,
                text=True,
                timeout=30,
            )
        if self._tmp_parent is not None and self._tmp_parent.exists():
            shutil.rmtree(self._tmp_parent, ignore_errors=True)
        self.root = None
        self._tmp_parent = None
        self._used_worktree = False


def read_files_snapshot(root: Path, rel_paths: Iterable[str]) -> dict[str, str]:
    """读取指定相对路径文件的只读文本快照。"""
    root_resolved = Path(root).resolve()
    snap: dict[str, str] = {}
    for raw in rel_paths:
        rel = str(raw).replace("\\", "/").strip().lstrip("./")
        if not rel:
            continue
        p = (root_resolved / rel).resolve()
        try:
            p.relative_to(root_resolved)
        except ValueError:
            continue
        if p.is_file():
            snap[rel] = p.read_text(encoding="utf-8", errors="replace")
    return snap
