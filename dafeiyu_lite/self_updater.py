"""GitHub 开源仓库自动检查、三路合并、模型冲突融合、门禁测试与自愈热部署引擎。

设计原则：
1. 隔离工作区：所有 git 操作与测试均在 `runtime/updater/repo` 内进行，不要求生产目录有 `.git`，也绝不污染正在运行的服务。
2. 内置控制台和定时任务出现冲突或校验失败即停止，不调用模型改写代码。
3. 数据绝对保护：永不覆写 `runtime/`、`.venv/`、`.env`、`data/stickers/`、`data/persona_v2.md` 及（默认保护的）`web_auth.py`。
4. 自愈回滚：部署前自动快照备份（默认保留最近 2 份）；Linux systemd 下通过独立的固定单元重启并轮询健康检查，启动异常自动还原备份并拉起服务。
"""

from __future__ import annotations

import ast
import asyncio
import base64
import filecmp
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import sys
import tarfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import __version__, update_recovery
from .update_recovery import (MANAGED_TOP_ITEMS, WEB_AUTH_REL_PATH, _sync_file_atomic, file_hash,
                              is_protected_rel_path, restore_backup, write_json)
from .integrations.plugins import is_newer_version, parse_version_tuple

logger = logging.getLogger(__name__)

DEFAULT_REPO_SLUG = "lijial74-sudo/-"
DEFAULT_REPO_URL = f"https://github.com/{DEFAULT_REPO_SLUG}.git"
DEFAULT_BRANCH = "main"
DEFAULT_RESTART_COMMAND = "sudo -n systemctl restart dafeiyu-lite.service"

BINARY_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".webm", ".mp4", ".mp3", ".wav", ".ogg", ".zip", ".gz", ".tar",
    ".sqlite3", ".db", ".pyc", ".pyo", ".so", ".dll", ".exe", ".woff", ".woff2", ".ttf",
})

MAX_CONFLICT_FILES_PER_RUN = 15
MAX_FILE_LLM_CHARS = 120_000
MAX_HISTORY_ITEMS = 15
MAX_REPAIR_ROUNDS = 2
CONFLICT_MARKERS = ("<<<<<<<", "=======", ">>>>>>>")

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,100}$")
_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")
_SECRET_PUSH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GitHub PAT", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("Google/Gemini API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("OpenAI/Anthropic Key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{24,}\b")),
    ("Private Key Block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)
VALID_CONFLICT_STRATEGIES: frozenset[str] = frozenset({"abort", "ai_merge", "prefer_upstream", "prefer_local"})


class SelfUpdateError(RuntimeError):
    """面向控制台与聊天可读展示的自更新异常（可附带结构化排查与解决指引）。"""

    def __init__(self, message: str, *, troubleshoot: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.troubleshoot = troubleshoot


def build_update_troubleshoot(
    err_msg: str,
    *,
    conflict_files: list[str] | None = None,
    verify_report: dict[str, Any] | None = None,
    same_version: bool = False,
) -> dict[str, Any]:
    """根据拒绝/失败原因生成面向用户的结构化问题定位与解决步骤（零敏感信息）。"""
    msg = str(err_msg or "").strip()
    files = [str(f).strip() for f in (conflict_files or []) if str(f).strip()][:10]

    if files or "冲突" in msg:
        steps = [
            "若此前通过手动方式升级过，先点「重置更新缓存并重检」重新对齐基线（绝不修改运行代码与数据）。",
            "若确实在本地做了想保留的更新，点「AI 融合本地与远端并同步」保留双方改动并通过全部门禁测试（配置写入 Token 后也可一并推回 GitHub）。",
            "若确认无需保留上方文件的本地手改，可点「以远端为准覆盖冲突并部署」（同步前自动打可回滚备份，绝不触碰数据库、人设、表情包与登录鉴权）。",
        ]
        if same_version:
            steps.insert(
                0,
                "当前本地与远端版本号一致，同版本号本地代码优先级更高：若确认以本机代码为准，可点击「将远端仓库同步为本地代码」，通过门禁校验后在远端最新提交之上线性同步（不改写历史）。",
            )
        return {
            "code": "conflict",
            "title": f"本地代码与上游提交存在冲突（{len(files)} 个文件）" if files else "本地代码与上游提交存在冲突",
            "cause": (
                "运行目录中存在与本次上游提交重叠的修改，或此前通过外部方式手动升级后，本地更新暂存基线仍停留在旧版本。"
            ),
            "files": files,
            "steps": steps,
            "can_reset_staging": True,
            "can_ai_merge": True,
            "can_align_upstream": True,
            "can_sync_remote_to_local": bool(same_version),
        }
    if "推送到 GitHub" in msg or "git push" in msg or "写入权限" in msg:
        return {
            "code": "push_failed",
            "title": "本地改动推送到 GitHub 失败",
            "cause": msg[:220] or "GitHub 凭据未配置、缺少写入权限或远端分支已有新提交。",
            "files": files,
            "steps": [
                "展开下方「同步设置」，确认已填写具备目标仓库写入权限（Contents: Read and write / repo）的 GitHub PAT 并保存。",
                "若提示远端分支有更新（non-fast-forward），先点「检查更新」拉取最新远端提交，再点「合并并推送到 GitHub」。",
            ],
            "can_reset_staging": False,
        }
    if "门禁校验未通过" in msg:
        failed_checks = [
            f"{c.get('name', '')}: {str(c.get('detail', ''))[:120]}"
            for c in ((verify_report or {}).get("checks") or [])
            if isinstance(c, dict) and not c.get("ok")
        ][:6]
        return {
            "code": "verify_failed",
            "title": "上线前自动校验门禁未通过，已拦截部署",
            "cause": "待部署代码在语法编译、前端 DOM/CSP 或单元测试门禁中未通过，运行目录未被修改。",
            "files": failed_checks,
            "steps": [
                "将鼠标悬停在上方失败的红色校验徽章上，或查看下方报错详情定位具体失败项。",
                "若为上游刚发布的缺陷，等待上游提交修复后再点「检查更新」；若为本机环境缺少依赖，补齐后重新点击「仅验证」。",
            ],
            "can_reset_staging": False,
        }
    if "上游历史与已部署提交不连续" in msg or "未找到与本地版本匹配的上游基线" in msg:
        return {
            "code": "history_diverged",
            "title": "本地更新基线与远端分支历史未对齐",
            "cause": "远端仓库可能发生过重整/换源，或本地 VERSION 与远端最近提交历史不匹配。",
            "files": [],
            "steps": [
                "点击下方「重置更新缓存并重检」清空旧暂存仓并按当前 VERSION 重新锚定基线。",
                "若重置后仍提示未找到基线，请核对「高级设置」里的仓库地址与分支是否正确，或在服务器手动同步一次最新代码。",
            ],
            "can_reset_staging": True,
        }
    if "依赖清单有变化" in msg:
        return {
            "code": "deps_changed",
            "title": "Python 依赖清单（requirements.txt）有更新",
            "cause": "为避免自动部署缺少新依赖导致启动失败，定时自动部署已暂停，改为人工确认。",
            "files": ["requirements.txt"],
            "steps": [
                "在服务器执行：/opt/dafeiyu-lite/.venv/bin/pip install -r /opt/dafeiyu-lite/requirements.txt",
                "确认依赖安装完成后，回到本页手动点击「验证并部署」。",
            ],
            "can_reset_staging": False,
        }
    if "校验期间运行目录已有新改动" in msg:
        return {
            "code": "live_changed",
            "title": "校验期间运行目录文件发生变化",
            "cause": "为防止覆盖你刚刚外部上传或修改的新文件，本次部署已自动取消。",
            "files": [],
            "steps": [
                "等待外部文件同步完成后，点击「检查更新」重新基于最新目录做一次校验并部署。",
            ],
            "can_reset_staging": False,
        }
    if "远端提交已变化" in msg:
        return {
            "code": "remote_changed",
            "title": "远端仓库刚刚推送了新提交",
            "cause": "目标提交与上次检查时不一致，为防止部署未经查看的新提交，系统已中止本次操作。",
            "files": [],
            "steps": [
                "点击「检查更新」刷新最新提交列表，确认无误后再点「验证并部署」。",
            ],
            "can_reset_staging": False,
        }
    if "低于当前版本" in msg or "阻止自动降级" in msg:
        return {
            "code": "downgrade_blocked",
            "title": "远端版本号低于当前运行版本，已阻止降级",
            "cause": "绑定仓库或分支中的 VERSION 低于当前线上版本（如需回退请使用下方本地备份快照）。",
            "files": ["VERSION"],
            "steps": [
                "检查「高级设置」中的仓库地址与分支是否填错。",
                "若确实需要回到旧版本，请直接使用下方「可回滚代码快照」一键回滚。",
            ],
            "can_reset_staging": False,
        }
    if "独立恢复服务未就绪" in msg:
        return {
            "code": "recovery_unavailable",
            "title": "独立重启与回滚服务未就绪",
            "cause": "服务器尚未安装或未启用 dafeiyu-lite-update.path 系统单元，定时自动部署已保护性中止。",
            "files": ["deploy/install.sh"],
            "steps": [
                "在服务器执行 sudo bash /opt/dafeiyu-lite/deploy/install.sh 安装并启用独立重启与回滚服务（不会覆盖配置与数据）。",
                "或者直接点击本页「验证并部署」手动同步代码，完成后再手动重启服务。",
            ],
            "can_reset_staging": False,
        }
    return {
        "code": "generic",
        "title": "本次同步未完成，运行目录未做改动",
        "cause": msg[:220] or "执行过程中发生异常。",
        "files": files,
        "steps": [
            "检查服务器网络能否正常访问 GitHub 及 git/node 环境是否可用。",
            "如系暂存缓存异常，可点击下方「重置更新缓存并重检」后重试。",
        ],
        "can_reset_staging": True,
    }


def normalize_repo_url(raw_repo: str, *, allow_local: bool = False) -> tuple[str, str]:
    """标准化仓库地址，返回 `(git_url, github_slug)`。

    - 支持 `owner/repo` 简写（如 `lijial74-sudo/-`）
    - 仅允许 GitHub 直接仓库地址，测试显式允许本地仓库。
    """
    raw = str(raw_repo or "").strip() or DEFAULT_REPO_URL
    if allow_local and (raw.startswith("file://") or Path(raw).is_dir()):
        return raw, ""
    slug = re.sub(r"^https://github\.com/", "", raw, flags=re.IGNORECASE).rstrip("/").removesuffix(".git")
    if (not _REPO_SLUG_RE.fullmatch(slug) or len(slug) > 160
            or any(part in (".", "..") for part in slug.split("/"))):
        raise SelfUpdateError("请填写 GitHub 仓库地址或 owner/repo，不能包含凭据、参数或子目录")
    return f"https://github.com/{slug}.git", slug


def normalize_branch(raw_branch: str) -> str:
    br = str(raw_branch or "").strip() or DEFAULT_BRANCH
    if (not _BRANCH_RE.fullmatch(br) or ".." in br or br.startswith("-") or br == "HEAD"
            or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in br.split("/"))):
        raise SelfUpdateError(f"非法的分支名称：{br}")
    return br


def _redact_token(text: str, token: str) -> str:
    out = str(text or "")
    tok = (token or "").strip()
    if tok:
        out = out.replace(tok, "***")
        b64 = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
        out = out.replace(b64, "***")
    return out


def _extract_code_block(raw_text: str) -> str:
    """从模型输出中提取完整文件内容（优先识别单个 fenced code block，兼容纯原文）。"""
    text = (raw_text or "").strip()
    if not text:
        return ""
    # 优先匹配最外层 ```lang\n...\n```（允许代码体内含反引号）
    m = re.match(r"^```[A-Za-z0-9_+-]*\r?\n(.*?)\r?\n```\s*$", text, flags=re.DOTALL)
    if m:
        return m.group(1)
    # 若前面带简短说明，定位首个 ``` 到最后一个 ```
    first = re.search(r"```[A-Za-z0-9_+-]*\r?\n", text)
    last = text.rfind("\n```")
    if first and last > first.end():
        return text[first.end():last]
    return text


def _has_conflict_markers(content: str) -> bool:
    for line in (content or "").splitlines():
        if line.startswith(CONFLICT_MARKERS):
            return True
    return False


def merge_changelog_json_texts(ours_text: str, theirs_text: str) -> str:
    """确定性合并两份 changelog.json：按版本号去重并保留全部历史版本记录（绝不丢历史）。"""
    ours = json.loads(ours_text)
    theirs = json.loads(theirs_text)
    if not isinstance(ours, dict) or not isinstance(theirs, dict):
        raise ValueError("changelog.json 根节点必须是对象")

    merged_map: dict[str, dict[str, Any]] = {}
    order_hint: list[str] = []

    def _ingest(src: dict[str, Any], *, prefer_overwrite: bool) -> None:
        for item in src.get("releases") or []:
            if not isinstance(item, dict):
                continue
            ver = str(item.get("version") or "").strip()
            if not ver:
                continue
            if ver not in merged_map:
                merged_map[ver] = dict(item)
                order_hint.append(ver)
            elif prefer_overwrite:
                # 合并 highlights 去重保留双方条目
                old_hl = list(merged_map[ver].get("highlights") or [])
                new_hl = list(item.get("highlights") or [])
                combined_hl: list[str] = []
                for h in new_hl + old_hl:
                    hs = str(h).strip()
                    if hs and hs not in combined_hl:
                        combined_hl.append(hs)
                merged_entry = dict(merged_map[ver])
                merged_entry.update(item)
                if combined_hl:
                    merged_entry["highlights"] = combined_hl
                merged_map[ver] = merged_entry

    # 先吃本地，再吃上游（同版本号优先采用上游完善后的文案并合并 highlights）
    _ingest(ours, prefer_overwrite=False)
    _ingest(theirs, prefer_overwrite=True)

    releases = list(merged_map.values())
    releases.sort(
        key=lambda r: (
            parse_version_tuple(str(r.get("version") or "")),
            str(r.get("date") or ""),
        ),
        reverse=True,
    )
    out = dict(ours)
    out.update(theirs)
    out["releases"] = releases
    if releases and releases[0].get("version"):
        out["current_version"] = str(releases[0]["version"]).strip()
    return json.dumps(out, ensure_ascii=False, indent=2) + "\n"


def merge_version_texts(ours_text: str, theirs_text: str) -> str:
    v_ours = (ours_text or "").strip()
    v_theirs = (theirs_text or "").strip()
    if not v_ours:
        return (v_theirs or __version__) + "\n"
    if not v_theirs:
        return v_ours + "\n"
    chosen = v_theirs if is_newer_version(v_theirs, v_ours) or v_theirs == v_ours else v_ours
    return chosen + "\n"


def _rmtree_force(path: Path) -> None:
    """跨平台删除暂存目录（兼容 Windows 下 Git 只读 `.git/objects/*` 文件）。"""
    def _clear_readonly(func: Callable[[str], Any], target: str, _exc: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly)
    else:
        shutil.rmtree(path, onerror=_clear_readonly)


def _is_probably_text_bytes(raw: bytes, rel_path: str) -> bool:
    """判断文件是否为可安全做 CRLF->LF 规范化的文本文件。"""
    if Path(rel_path).suffix.lower() in BINARY_EXTS:
        return False
    return b"\x00" not in raw[:8192]


def _git_blob_sha1(raw: bytes, rel_path: str, *, normalize_crlf: bool = False) -> str:
    data = raw.replace(b"\r\n", b"\n") if normalize_crlf and _is_probably_text_bytes(raw, rel_path) else raw
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def _version_relation(local: str, remote: str) -> str:
    """比较本地与远端语义化版本关系：same / remote_newer / local_newer / unknown / invalid。"""
    if not remote:
        return "unknown"
    if not _VERSION_RE.fullmatch(local) or not _VERSION_RE.fullmatch(remote):
        return "invalid"
    if is_newer_version(local, remote):
        return "local_newer"
    if is_newer_version(remote, local):
        return "remote_newer"
    return "same"


def _build_same_version_summary(
    *,
    local_version: str,
    diff_count: int,
    behind_count: int,
    ahead_count: int,
) -> str:
    if diff_count <= 0:
        return ""
    if behind_count > 0 and ahead_count > 0:
        return (
            f"当前本地与远端版本号一致（v{local_version}），但双方各有修改（共 {diff_count} 个受管文件差异）；"
            "同版本号本地代码优先级更高，可选择验证后将远端仓库同步为本地代码。"
        )
    if behind_count > 0:
        return (
            f"当前本地与远端版本号一致（v{local_version}），但远端存在 {behind_count} 条不同提交（共 {diff_count} 个受管文件差异）；"
            "同版本号本地代码优先级更高，可选择拉取部署，或验证后将远端仓库同步为本地代码。"
        )
    return (
        f"当前本地与远端版本号一致（v{local_version}），但本地有 {diff_count} 个受管文件与远端不一致；"
        "同版本号本地代码优先级更高，可选择验证后将远端仓库同步为本地代码。"
    )


def _version_block(local: str, remote: str) -> str:
    """提交数量不能证明版本前进。仅接受可比较的数字版本。"""
    if not _VERSION_RE.fullmatch(local) or not _VERSION_RE.fullmatch(remote):
        return "本地或远端版本缺失或无效，无法安全更新，请核对 VERSION"
    if is_newer_version(local, remote):
        return f"远端版本 v{remote} 低于当前部署版本 v{local}，无法反向更新"
    return ""


def _read_version_file(root: Path) -> str:
    vp = root / "VERSION"
    if vp.is_file():
        try:
            txt = vp.read_text(encoding="utf-8").strip()
            if txt:
                return txt
        except OSError:
            pass
    return __version__


def _iter_managed_files(root: Path, *, allow_web_auth_update: bool = False) -> dict[str, Path]:
    """扫描目录下所有受管代码与资源文件，返回 `{posix_rel_path: abs_path}`。"""
    found: dict[str, Path] = {}
    for top in MANAGED_TOP_ITEMS:
        target = root / top
        if target.is_symlink() or any(p.is_symlink() for p in target.parents if p != root and root in p.parents):
            raise SelfUpdateError(f"受管路径不允许符号链接：{top}")
        if not target.exists():
            continue
        if target.is_file():
            if not is_protected_rel_path(top, allow_web_auth_update=allow_web_auth_update):
                found[top] = target
        elif target.is_dir():
            for p in target.rglob("*"):
                if p.is_symlink():
                    raise SelfUpdateError(f"受管路径不允许符号链接：{p.relative_to(root)}")
                if not p.is_file():
                    continue
                rel = p.relative_to(root).as_posix()
                if is_protected_rel_path(rel, allow_web_auth_update=allow_web_auth_update):
                    continue
                found[rel] = p
    return found


@dataclass(slots=True)
class UpdateSettings:
    repo_url: str = DEFAULT_REPO_URL
    branch: str = DEFAULT_BRANCH
    sync_mode: str = "auto"  # "auto" | "confirm" | "manual"
    check_interval_hours: int = 6
    auto_restart: bool = True
    restart_command: str = DEFAULT_RESTART_COMMAND
    run_unit_tests: bool = True
    allow_web_auth_update: bool = False
    max_backups: int = 2
    github_token: str = field(default="", repr=False)
    enabled: bool = True

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None, secrets_map: dict[str, str] | None = None) -> "UpdateSettings":
        c = cfg if isinstance(cfg, dict) else {}
        s = secrets_map if isinstance(secrets_map, dict) else {}
        mode = str(c.get("sync_mode") or "auto").strip().lower()
        if mode not in ("auto", "confirm", "manual"):
            mode = "manual"
        try:
            interval = max(1, min(168, int(c.get("check_interval_hours") or 6)))
        except (TypeError, ValueError):
            interval = 6
        raw_restart = c.get("auto_restart", True)
        auto_restart = raw_restart if isinstance(raw_restart, bool) else str(raw_restart).strip().lower() not in ("false", "0", "no", "off")
        raw_tests = c.get("run_unit_tests", True)
        run_tests = raw_tests if isinstance(raw_tests, bool) else str(raw_tests).strip().lower() not in ("false", "0", "no", "off")
        raw_auth = c.get("allow_web_auth_update", False)
        allow_auth = raw_auth if isinstance(raw_auth, bool) else str(raw_auth).strip().lower() in ("true", "1", "yes", "on")
        restart_cmd = str(c.get("restart_command") or "").strip() or DEFAULT_RESTART_COMMAND
        return cls(
            repo_url=str(c.get("repo_url") or "").strip() or DEFAULT_REPO_URL,
            branch=str(c.get("branch") or "").strip() or DEFAULT_BRANCH,
            sync_mode=mode,
            check_interval_hours=interval,
            auto_restart=auto_restart,
            restart_command=restart_cmd,
            run_unit_tests=run_tests,
            allow_web_auth_update=allow_auth,
            max_backups=2,
            github_token=str(s.get("github_token") or "").strip(),
            enabled=str(c.get("enabled", True)).strip().lower() in ("true", "1", "yes", "on"),
        )


    def public_config(self) -> dict[str, Any]:
        try:
            url, _ = normalize_repo_url(self.repo_url)
        except SelfUpdateError:
            url = ""
        return {
            "enabled": self.enabled, "repo_url": url, "branch": self.branch, "sync_mode": self.sync_mode,
            "check_interval_hours": self.check_interval_hours, "run_unit_tests": self.run_unit_tests,
            "auto_restart": self.auto_restart, "token_configured": bool(self.github_token),
        }

    def validated_changes(self, body: dict) -> tuple[dict, str | None]:
        allowed = {"enabled", "repo_url", "branch", "sync_mode", "check_interval_hours",
                   "run_unit_tests", "auto_restart", "github_token"}
        if not isinstance(body, dict) or not body or set(body) - allowed:
            raise ValueError("请检查仓库同步设置项")
        for key in ("enabled", "run_unit_tests", "auto_restart"):
            if key in body and type(body[key]) is not bool:
                raise ValueError("开关必须是布尔值")
        for key in ("repo_url", "branch", "sync_mode"):
            if key in body and (not isinstance(body[key], str) or not body[key].strip()):
                raise ValueError("请填写仓库、分支和更新模式")
        if "sync_mode" in body and body["sync_mode"] not in ("auto", "confirm", "manual"):
            raise ValueError("请选择有效的同步模式")
        hours = body.get("check_interval_hours", self.check_interval_hours)
        if type(hours) is not int or not 1 <= hours <= 168:
            raise ValueError("检查间隔应为 1 到 168 的整数小时")
        changes = dict(body)
        token = changes.pop("github_token", None)
        if "github_token" in body and (not isinstance(token, str) or len(token) > 512 or
                                      any(ch.isspace() for ch in token)):
            raise ValueError("请检查 GitHub 凭据")
        if "repo_url" in changes:
            changes["repo_url"] = normalize_repo_url(changes["repo_url"])[0]
        if "branch" in changes:
            changes["branch"] = normalize_branch(changes["branch"])
        return changes, token


LLMCompleteFn = Callable[[str, str], Awaitable[tuple[str, str]]]


class SelfUpdater:
    """管理 GitHub 上游检测、隔离暂存区三路合并、模型智能解冲突、测试门禁与安全热部署。"""

    def __init__(
        self,
        *,
        app_root: Path,
        runtime_dir: Path,
        webui_host: str = "127.0.0.1",
        webui_port: int = 18080,
        llm_complete: LLMCompleteFn | None = None,
        allow_local_repos: bool = False,
        unit_test_args: list[str] | None = None,
        chat_busy: Callable[[], bool] | None = None,
    ) -> None:
        self.app_root = Path(app_root).resolve()
        self.updater_dir = Path(runtime_dir).resolve() / "updater"
        self.repo_dir = self.updater_dir / "repo"
        self.backups_dir = self.updater_dir / "backups"
        self.state_path = self.updater_dir / "state.json"
        self.manifest_path = self.updater_dir / "managed_files.json"
        self.watchdog_path = self.updater_dir / "restart_watchdog.py"
        self.webui_host = webui_host or "127.0.0.1"
        self.webui_port = int(webui_port or 18080)
        self.llm_complete = llm_complete
        self.allow_local_repos = bool(allow_local_repos)
        self.unit_test_args = list(unit_test_args) if unit_test_args is not None else None
        self._lock = asyncio.Lock()
        self._bg_task: asyncio.Task | None = None
        self.chat_busy = chat_busy or (lambda: False)
        self.boot_id = secrets.token_hex(12)
        self._started_at = time.time()
        self._state: dict[str, Any] = self._load_state()

    def _default_state(self) -> dict[str, Any]:
        return {
            "status": "idle",
            "running": False,
            "stage": "idle",
            "stage_message": "尚未检查更新",
            "repo_url": DEFAULT_REPO_URL,
            "repo_slug": DEFAULT_REPO_SLUG,
            "branch": DEFAULT_BRANCH,
            "local_version": _read_version_file(self.app_root),
            "remote_version": "",
            "last_checked_at": 0.0,
            "last_deployed_at": 0.0,
            "last_applied_sha": "",
            "last_remote_sha": "",
            "behind_count": 0,
            "ahead_count": 0,
            "local_changed_files": [],
            "remote_diff_files": [],
            "remote_diff_count": 0,
            "pending_commits": [],
            "ready_to_deploy": False,
            "last_pushed_at": 0.0,
            "last_pushed_sha": "",
            "last_merge_mode": "",
            "last_ai_resolved_files": [],
            "last_ai_model": "",
            "last_run_summary": "",
            "last_verify_report": {},
            "last_error": "",
            "last_troubleshoot": {},
            "history": [],
            "updated_at": time.time(),
        }

    def _load_state(self) -> dict[str, Any]:
        base = self._default_state()
        if self.state_path.is_file():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    base.update(raw)
            except (OSError, json.JSONDecodeError):
                pass
        # 进程刚重启后，若上次状态还停在 running=True，复位运行标志
        base["running"] = False
        base["local_version"] = _read_version_file(self.app_root)
        return base

    def _save_state(self) -> None:
        self.updater_dir.mkdir(parents=True, exist_ok=True)
        self._state["updated_at"] = time.time()
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _set_stage(self, stage: str, message: str, *, status: str | None = None) -> None:
        self._state["stage"] = stage
        self._state["stage_message"] = message
        if status is not None:
            self._state["status"] = status
        self._save_state()

    def _append_history(self, entry: dict[str, Any]) -> None:
        hist = list(self._state.get("history") or [])
        hist.insert(0, entry)
        self._state["history"] = hist[:MAX_HISTORY_ITEMS]

    def list_backups(self) -> list[dict[str, Any]]:
        if not self.backups_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(self.backups_dir.glob("backup-*.tar.gz"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                st = p.stat()
                items.append({
                    "name": p.name,
                    "size_kb": round(st.st_size / 1024.0, 1),
                    "created_at": st.st_mtime,
                })
            except OSError:
                continue
        return items

    def reset_source(self) -> None:
        """仓库或分支切换后立即清掉旧提交和确认状态，保留历史及备份。"""
        self._state.update(last_remote_sha="", last_applied_sha="", last_checked_at=0, behind_count=0,
                           ahead_count=0, local_changed_files=[], remote_diff_files=[], remote_diff_count=0,
                           ready_to_deploy=False, skipped_sha="", remote_version="", pending_commits=[],
                           last_error="", last_troubleshoot={}, last_verify_report={}, last_run_summary="",
                           needs_reclone=True)
        self._set_stage("idle", "更新来源已变更，请重新检查", status="idle")

    async def reset_staging_and_check(self, settings: UpdateSettings) -> dict[str, Any]:
        """安全重置暂存更新缓存（绝不修改运行目录、数据库、配置或备份）并立即重新检查。"""
        if self._busy() or self.get_snapshot(settings)["running"]:
            return {"ok": False, "error": "已有同步任务正在执行，请稍后再试"}
        async with self._lock:
            if self.repo_dir.exists() and not self.repo_dir.is_symlink():
                await asyncio.to_thread(_rmtree_force, self.repo_dir)
            self._state.update(
                last_remote_sha="",
                last_applied_sha="",
                behind_count=0,
                ahead_count=0,
                local_changed_files=[],
                remote_diff_files=[],
                remote_diff_count=0,
                ready_to_deploy=False,
                remote_version="",
                pending_commits=[],
                last_error="",
                last_troubleshoot={},
                last_verify_report={},
                needs_reclone=True,
            )
            self._save_state()
        return await self.check_updates(settings)

    def _auto_deploy_blocker(self, settings: UpdateSettings) -> str:
        if not settings.run_unit_tests:
            return "自动部署需要开启单元测试，当前仅检查更新。"
        if not settings.auto_restart:
            return "自动重启已关闭，检查后请手动确认部署。"
        if not shutil.which("node"):
            return "缺少 Node.js，无法校验页面脚本，当前仅检查更新。"
        if not self._restart_supported(settings.restart_command):
            return "未检测到可独立运行的重启与回滚服务，当前仅检查更新。"
        return ""

    def _busy(self) -> bool:
        return self._lock.locked() or self._rsi_restarting() or (self._bg_task is not None and not self._bg_task.done()
                                      and self._bg_task != asyncio.current_task())

    def _rsi_restarting(self) -> bool:
        return (self.updater_dir == self.app_root / "runtime" / "updater"
                and update_recovery.rsi_restart_status(self.app_root).get("state") in {"restarting", "recovering"})

    @asynccontextmanager
    async def exclusive_code_change(self):
        """与单条 RSI 审批共用部署锁，避免同步、回滚同时改写运行目录。"""
        if self._busy() or self.get_snapshot().get("restart_pending"):
            raise ValueError("GitHub 同步任务正在运行，请稍后再操作")
        async with self._lock:
            yield

    def get_snapshot(self, settings: UpdateSettings | None = None) -> dict[str, Any]:
        # 重新读取一次磁盘状态以捕获看门狗异步写入的重启/回滚结果
        if not self._lock.locked() and self.state_path.is_file():
            try:
                disk = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    self._state.update(disk)
            except (OSError, json.JSONDecodeError):
                pass
        snap = dict(self._state)
        snap["running"] = bool(self._lock.locked() or self._rsi_restarting()
                               or (self._bg_task is not None and not self._bg_task.done()))
        if snap["status"] == "restarting" and not snap["running"]:
            if time.time() - snap["updated_at"] < 280:
                snap["running"] = True
            else:
                snap.update(status="restart_failed", stage="failed", stage_message="未收到重启结果，请检查服务日志")
        if snap["status"] == "deployed_need_restart" and snap["last_deployed_at"] <= self._started_at and snap["local_version"] == __version__:
            snap.update(status="deployed", stage="deployed", stage_message="已加载更新后的代码")
        snap["restart_pending"] = (snap.get("last_deployed_at", 0) > self._started_at
                                   or snap["status"] in ("restart_failed", "rollback_failed"))
        snap["local_version"] = _read_version_file(self.app_root)
        remote_ver = str(snap.get("remote_version") or "").strip()
        version_rel = _version_relation(snap["local_version"], remote_ver) if snap.get("last_remote_sha") else "unknown"
        snap["version_relation"] = version_rel
        reason = _version_block(snap["local_version"], remote_ver) if snap.get("last_remote_sha") else ""
        snap["version_block"] = reason
        snap["outbound_only"] = bool(reason and not snap["behind_count"] and snap["ahead_count"]
                                     and _VERSION_RE.fullmatch(snap["local_version"])
                                     and _VERSION_RE.fullmatch(remote_ver))
        diff_files = list(snap.get("remote_diff_files") or snap.get("local_changed_files") or [])
        diff_count = int(snap.get("remote_diff_count") or len(diff_files))
        snap["remote_diff_files"] = diff_files
        snap["remote_diff_count"] = diff_count
        same_ver_diff = bool(snap.get("last_remote_sha") and version_rel == "same" and diff_count > 0)
        snap["same_version_code_diff"] = same_ver_diff
        snap["local_priority_sync_available"] = bool(
            same_ver_diff
            and not snap["running"]
            and snap["status"] not in ("restart_failed", "rollback_failed")
        )
        snap["same_version_summary"] = (
            _build_same_version_summary(
                local_version=snap["local_version"],
                diff_count=diff_count,
                behind_count=int(snap.get("behind_count") or 0),
                ahead_count=int(snap.get("ahead_count") or 0),
            )
            if same_ver_diff
            else ""
        )
        if reason and not snap["running"] and not snap["restart_pending"]:
            snap.update(status="version_blocked", stage="version_blocked", stage_message=reason, ready_to_deploy=False)
        snap["primary_repo_url"] = DEFAULT_REPO_URL
        snap["primary_repo_slug"] = DEFAULT_REPO_SLUG
        snap["primary_branch"] = DEFAULT_BRANCH
        snap["git_available"] = bool(shutil.which("git"))
        snap["node_available"] = bool(shutil.which("node"))
        snap["backups"] = self.list_backups()
        if settings is not None:
            try:
                git_url, slug = normalize_repo_url(settings.repo_url, allow_local=self.allow_local_repos)
                snap["configured_repo_url"] = git_url
                snap["configured_repo_slug"] = slug
            except SelfUpdateError:
                snap["configured_repo_url"] = ""
                snap["configured_repo_slug"] = ""
            snap["configured_branch"] = settings.branch
            snap["is_primary_repo"] = bool(
                snap["configured_repo_url"] == DEFAULT_REPO_URL and snap["configured_branch"] == DEFAULT_BRANCH
            )
            snap["sync_mode"] = settings.sync_mode
            snap["check_interval_hours"] = settings.check_interval_hours
            snap["auto_restart"] = settings.auto_restart
            snap["auto_deploy_blocker"] = self._auto_deploy_blocker(settings)
            snap["restart_supported"] = self._restart_supported(settings.restart_command)
        return snap

    async def _run_cmd(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout_sec: float = 90.0,
        env_extra: dict[str, str] | None = None,
        token: str = "",
    ) -> tuple[int, str, str]:
        # 不向暂存仓库中的测试、钩子或其他子进程传递机器人密钥和个人 Git 配置。
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "SSL_CERT_FILE",
                "SSL_CERT_DIR") if k in os.environ}
        env.update(HOME=str(self.updater_dir), GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull)
        if env_extra:
            env.update(env_extra)
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except (asyncio.TimeoutError, asyncio.CancelledError) as err:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            if isinstance(err, asyncio.CancelledError):
                raise
            raise SelfUpdateError(f"命令执行超时（>{int(timeout_sec)}s）：{args[0]}")
        out = _redact_token(out_b.decode("utf-8", errors="replace"), token)
        err = _redact_token(err_b.decode("utf-8", errors="replace"), token)
        return int(proc.returncode or 0), out, err

    async def _run_git(
        self,
        git_args: list[str],
        *,
        cwd: Path | None = None,
        token: str = "",
        timeout_sec: float = 90.0,
        check: bool = True,
    ) -> tuple[int, str, str]:
        git_bin = shutil.which("git")
        if not git_bin:
            raise SelfUpdateError("服务器未安装 git 命令，无法执行仓库同步")
        cmd = [git_bin, "-c", f"core.hooksPath={os.devnull}", "-c", "http.followRedirects=false", *git_args]
        extra = {"GIT_ALLOW_PROTOCOL": "https:file" if self.allow_local_repos else "https"}
        if token:
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
            extra = {**extra, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                     "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}
        rc, out, err = await self._run_cmd(cmd, cwd=cwd, timeout_sec=timeout_sec, token=token, env_extra=extra)
        if check and rc != 0:
            detail = (err.strip() or out.strip() or f"exit={rc}")[:400]
            raise SelfUpdateError(f"git {' '.join(git_args[:2])} 失败：{detail}")
        return rc, out, err

    def _copy_live_files(self, allow_web_auth_update: bool) -> dict[str, str]:
        """将当前生产目录受管文件快照进 staging 的 local-live 分支，返回真实运行目录文件的内容指纹。

        注意：若生产目录文本文件因跨平台传输带有 CRLF 而暂存仓为 LF，写入暂存仓时自动规范为 LF，
        防止仅因换行符差异制造假冲突；同时返回线上原始文件指纹供部署前防篡改核验。
        """
        live_files = _iter_managed_files(self.app_root, allow_web_auth_update=allow_web_auth_update)
        staging_files = _iter_managed_files(self.repo_dir, allow_web_auth_update=allow_web_auth_update)
        live_snapshot = {rel: file_hash(live_path) for rel, live_path in live_files.items()}

        # 删除 live 中不存在但 staging 中存在的受管文件（仅针对本机确实删除过的文件）
        for rel, st_path in staging_files.items():
            if rel not in live_files:
                st_path.unlink()

        # 写入/覆盖所有 live 受管文件
        for rel, live_path in live_files.items():
            dst = self.repo_dir / rel
            if dst.is_file():
                try:
                    if filecmp.cmp(dst, live_path, shallow=False):
                        continue
                except OSError:
                    pass
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                live_bytes = live_path.read_bytes()
            except OSError:
                shutil.copy2(live_path, dst)
                continue
            if b"\r\n" in live_bytes and _is_probably_text_bytes(live_bytes, rel):
                dst_uses_lf = True
                dst_bytes: bytes | None = None
                if dst.is_file():
                    try:
                        dst_bytes = dst.read_bytes()
                        dst_uses_lf = b"\r\n" not in dst_bytes
                    except OSError:
                        dst_bytes = None
                if dst_uses_lf:
                    normalized = live_bytes.replace(b"\r\n", b"\n")
                    if dst_bytes is not None and normalized == dst_bytes:
                        continue
                    dst.write_bytes(normalized)
                    try:
                        shutil.copystat(live_path, dst)
                    except OSError:
                        pass
                    continue
            shutil.copy2(live_path, dst)

        return live_snapshot

    async def _sync_live_into_staging_branch(self, *, allow_web_auth_update: bool) -> dict[str, str]:
        snapshot = await asyncio.to_thread(self._copy_live_files, allow_web_auth_update)
        _rc, status_out, _err = await self._run_git(["status", "--porcelain"], cwd=self.repo_dir)
        if not status_out.strip():
            return snapshot
        await self._run_git(["add", "-A"], cwd=self.repo_dir)
        await self._run_git(
            ["commit", "-m", f"chore(updater): snapshot live instance v{_read_version_file(self.app_root)}"],
            cwd=self.repo_dir,
        )
        return snapshot

    async def _pick_closest_commit(self, candidates_old_to_new: list[str]) -> str:
        """在同一版本号对应多条提交时，按受管文件 Git Blob 指纹（忽略纯 CRLF 差异）挑出最贴近线上目录的提交。"""
        if len(candidates_old_to_new) <= 1:
            return candidates_old_to_new[0]
        oldest = candidates_old_to_new[0]
        newest = candidates_old_to_new[-1]
        rc_d, diff_out, _ = await self._run_git(
            ["diff", "--name-only", oldest, newest], cwd=self.repo_dir, check=False,
        )
        if rc_d != 0 or not diff_out.strip():
            return oldest
        changed_paths = [
            rel.strip() for rel in diff_out.splitlines()
            if rel.strip() and not is_protected_rel_path(rel.strip(), allow_web_auth_update=False)
        ]
        if not changed_paths:
            return oldest

        def _compute_live_blobs() -> dict[str, str | None]:
            res: dict[str, str | None] = {}
            for rel in changed_paths:
                p = self.app_root / rel
                if p.is_file() and not p.is_symlink():
                    try:
                        res[rel] = _git_blob_sha1(p.read_bytes(), rel, normalize_crlf=True)
                    except OSError:
                        res[rel] = None
                else:
                    res[rel] = None
            return res

        live_blobs = await asyncio.to_thread(_compute_live_blobs)
        best_sha = oldest
        best_mismatch = len(changed_paths) + 1
        # 从旧到新遍历：仅当某条新提交严格减少差异数时才推进，防止误跳过上游补丁
        for cand in candidates_old_to_new[-20:]:
            rc_t, tree_out, _ = await self._run_git(
                ["ls-tree", "-r", cand, "--", *changed_paths], cwd=self.repo_dir, check=False,
            )
            if rc_t != 0:
                continue
            cand_blobs: dict[str, str] = {}
            for line in tree_out.splitlines():
                if "\t" not in line:
                    continue
                meta, path_part = line.split("\t", 1)
                parts = meta.split()
                if len(parts) >= 3:
                    cand_blobs[path_part.strip()] = parts[2].strip()
            mismatch = sum(1 for rel in changed_paths if cand_blobs.get(rel) != live_blobs.get(rel))
            if mismatch < best_mismatch:
                best_mismatch = mismatch
                best_sha = cand
        return best_sha

    async def _find_best_ancestor_commit(self, branch: str, local_ver: str) -> str:
        """在上游提交历史中寻找最匹配当前线上 VERSION 与文件指纹的共同祖先提交，避免无谓冲突。"""
        # 有真实工作树时优先使用它的提交；否则先定位该 VERSION 的区间，并在同版本多提交中按指纹精确匹配。
        if (self.app_root / ".git").exists():
            rc, head, _ = await self._run_git(["rev-parse", "HEAD"], cwd=self.app_root, check=False)
            if not rc:
                sha = head.strip()
                rc, _, _ = await self._run_git(["merge-base", "--is-ancestor", sha, f"origin/{branch}"],
                                               cwd=self.repo_dir, check=False)
                if not rc:
                    _, version, _ = await self._run_git(["show", f"{sha}:VERSION"], cwd=self.repo_dir, check=False)
                    if version.strip() == local_ver:
                        return sha
        _, revs, _ = await self._run_git(
            ["rev-list", "--first-parent", "-n", "80", f"origin/{branch}", "--", "VERSION"], cwd=self.repo_dir,
        )
        next_version_sha = ""
        base_ver_sha = ""
        for sha in revs.splitlines():
            sha = sha.strip()
            if not sha:
                continue
            rc, version, _ = await self._run_git(["show", f"{sha}:VERSION"], cwd=self.repo_dir, check=False)
            if not rc and version.strip() == local_ver:
                base_ver_sha = sha
                break
            next_version_sha = sha
        if not base_ver_sha:
            raise SelfUpdateError("未找到与本地版本匹配的上游基线，请核对仓库、分支与版本，未修改运行目录")

        upper_ref = f"{next_version_sha}^" if next_version_sha else f"origin/{branch}"
        rc_span, span_out, _ = await self._run_git(
            ["rev-list", "--first-parent", "--reverse", f"{base_ver_sha}..{upper_ref}"],
            cwd=self.repo_dir,
            check=False,
        )
        candidates = [base_ver_sha]
        if rc_span == 0 and span_out.strip():
            candidates.extend(line.strip() for line in span_out.splitlines() if line.strip())
        if len(candidates) <= 1:
            return base_ver_sha
        return await self._pick_closest_commit(candidates)

    async def _ensure_staging_repo(self, settings: UpdateSettings) -> tuple[str, str, str]:
        """初始化或刷新隔离暂存 Git 仓库，返回 `(git_url, slug, branch)`。"""
        git_url, slug = normalize_repo_url(settings.repo_url, allow_local=self.allow_local_repos)
        branch = normalize_branch(settings.branch)
        self.updater_dir.mkdir(parents=True, exist_ok=True)

        need_reclone = (not (self.repo_dir / ".git").is_dir() or self._state.get("needs_reclone")
                        or self._state.get("branch") != branch)
        if not need_reclone:
            rc_r, cur_url, _ = await self._run_git(
                ["remote", "get-url", "origin"], cwd=self.repo_dir, check=False
            )
            local_ref, _, _ = await self._run_git(
                ["show-ref", "--verify", "--quiet", "refs/heads/local-live"], cwd=self.repo_dir, check=False)
            if local_ref or rc_r != 0 or cur_url.strip() != git_url:
                need_reclone = True

        if need_reclone:
            if self.repo_dir.is_symlink():
                raise SelfUpdateError("暂存目录不能为符号链接")
            if self.repo_dir.exists():
                await asyncio.to_thread(_rmtree_force, self.repo_dir)
            await self._run_git(
                ["clone", "--no-tags", "--depth", "180", "--branch", branch, git_url, str(self.repo_dir)],
                token=settings.github_token,
                timeout_sec=120.0,
            )
            await self._run_git(["config", "user.name", "dafeiyu-auto-updater"], cwd=self.repo_dir)
            await self._run_git(["config", "user.email", "updater@dafeiyu.local"], cwd=self.repo_dir)
            exclude_path = self.repo_dir / ".git" / "info" / "exclude"
            exclude_path.parent.mkdir(parents=True, exist_ok=True)
            existing_exc = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
            if "__pycache__/" not in existing_exc:
                exclude_path.write_text(
                    existing_exc + ("\n" if existing_exc and not existing_exc.endswith("\n") else "") + "__pycache__/\n*.pyc\n*.pyo\n",
                    encoding="utf-8",
                )
            local_ver = _read_version_file(self.app_root)
            base_sha = await self._find_best_ancestor_commit(branch, local_ver)
            await self._run_git(["checkout", "-B", "local-live", base_sha], cwd=self.repo_dir)
            self._state["last_applied_sha"] = base_sha
        else:
            # 清理可能残留的半合并状态
            await self._run_git(["merge", "--abort"], cwd=self.repo_dir, check=False)
            await self._run_git(["checkout", "-f", "local-live"], cwd=self.repo_dir)
            await self._run_git(["reset", "--hard", "HEAD"], cwd=self.repo_dir)
            await self._run_git(
                ["fetch", "--no-tags", "origin", f"refs/heads/{branch}"],
                cwd=self.repo_dir,
                token=settings.github_token,
                timeout_sec=90.0,
            )
            # 确保 origin/<branch> 指向 FETCH_HEAD
            await self._run_git(["update-ref", f"refs/remotes/origin/{branch}", "FETCH_HEAD"], cwd=self.repo_dir)

            # 若运行目录已通过外部方式升级到新版本或同版本新补丁，自动重定位 local-live 基线，避免假冲突
            live_ver = _read_version_file(self.app_root)
            rc_mb, mb_out, _ = await self._run_git(
                ["merge-base", "local-live", f"origin/{branch}"], cwd=self.repo_dir, check=False,
            )
            mb_sha = mb_out.strip() if rc_mb == 0 else ""
            mb_ver = ""
            if mb_sha:
                rc_mv, mv_out, _ = await self._run_git(
                    ["show", f"{mb_sha}:VERSION"], cwd=self.repo_dir, check=False,
                )
                mb_ver = mv_out.strip() if rc_mv == 0 else ""
            if live_ver:
                try:
                    rebased_sha = await self._find_best_ancestor_commit(branch, live_ver)
                except SelfUpdateError:
                    rebased_sha = ""
                should_reanchor = False
                if rebased_sha and rebased_sha != mb_sha:
                    if rc_mb != 0 or (mb_ver and mb_ver != live_ver):
                        should_reanchor = True
                    elif mb_sha:
                        rc_anc, _, _ = await self._run_git(
                            ["merge-base", "--is-ancestor", mb_sha, rebased_sha],
                            cwd=self.repo_dir, check=False,
                        )
                        if rc_anc == 0:
                            should_reanchor = True
                if should_reanchor:
                    await self._run_git(["checkout", "-B", "local-live", rebased_sha], cwd=self.repo_dir)
                    self._state["last_applied_sha"] = rebased_sha
                    self._state["local_version"] = live_ver

        applied = self._state.get("last_applied_sha")
        if applied:
            rc, _, _ = await self._run_git(
                ["merge-base", "--is-ancestor", applied, f"origin/{branch}"], cwd=self.repo_dir, check=False,
            )
            if rc:
                raise SelfUpdateError("上游历史与已部署提交不连续，请核对仓库历史后人工处理")
        self._state["needs_reclone"] = False
        self._state["repo_url"] = git_url
        self._state["repo_slug"] = slug
        self._state["branch"] = branch
        return git_url, slug, branch

    async def _diff_managed_files_vs_remote(self, branch: str) -> list[str]:
        """比较远端 origin/<branch> 与 local-live 之间所有受管文件的实际内容差异（排除受保护路径）。"""
        rc_d, diff_out, _ = await self._run_git(
            ["diff", "--name-only", f"origin/{branch}", "local-live"],
            cwd=self.repo_dir,
            check=False,
        )
        if rc_d != 0 or not diff_out.strip():
            return []
        return [
            line.strip()
            for line in diff_out.splitlines()
            if line.strip() and not is_protected_rel_path(line.strip(), allow_web_auth_update=False)
        ]

    async def _list_pending_commits(self, branch: str, limit: int = 12) -> list[dict[str, str]]:
        rc, out, _ = await self._run_git(
            [
                "log",
                f"local-live..origin/{branch}",
                f"-n{max(1, limit)}",
                "--pretty=format:%H%x1f%h%x1f%s%x1f%an%x1f%ai",
            ],
            cwd=self.repo_dir,
            check=False,
        )
        if rc != 0 or not out.strip():
            return []
        commits: list[dict[str, str]] = []
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) >= 5:
                commits.append({
                    "sha": parts[0].strip(),
                    "short_sha": parts[1].strip(),
                    "subject": parts[2].strip()[:140],
                    "author": parts[3].strip()[:40],
                    "date": parts[4].strip()[:25],
                })
        return commits

    async def check_updates(self, settings: UpdateSettings) -> dict[str, Any]:
        """检查绑定 GitHub 仓库是否有新提交（零 Token 消耗，不修改生产目录）。"""
        if self._busy() or self.get_snapshot(settings)["running"]:
            return {"ok": False, "error": "已有同步任务正在执行"}
        async with self._lock:
            self._set_stage("checking", "正在拉取 GitHub 远端提交列表…", status="checking")
            try:
                git_url, slug, branch = await self._ensure_staging_repo(settings)
                await self._sync_live_into_staging_branch(
                    allow_web_auth_update=settings.allow_web_auth_update
                )
                _, remote_sha, _ = await self._run_git(["rev-parse", f"origin/{branch}"], cwd=self.repo_dir)
                remote_sha = remote_sha.strip()
                rc_rv, rv_out, _ = await self._run_git(["show", f"origin/{branch}:VERSION"], cwd=self.repo_dir, check=False)
                remote_ver = rv_out.strip() if rc_rv == 0 else ""

                pending = await self._list_pending_commits(branch, limit=15)
                _, cnt_out, _ = await self._run_git(
                    ["rev-list", "--count", f"local-live..origin/{branch}"], cwd=self.repo_dir
                )
                behind_count = int((cnt_out or "0").strip() or "0")
                _, ahead_out, _ = await self._run_git(
                    ["rev-list", "--count", f"origin/{branch}..local-live"], cwd=self.repo_dir
                )
                ahead_count = int((ahead_out or "0").strip() or "0")
                all_remote_diff_files = await self._diff_managed_files_vs_remote(branch)
                remote_diff_count = len(all_remote_diff_files)
                remote_diff_files = all_remote_diff_files[:20]
                local_changed_files: list[str] = []
                if ahead_count > 0:
                    local_changed_files = list(remote_diff_files)
                    if not local_changed_files:
                        ahead_count = 0

                self._state["last_checked_at"] = time.time()
                if remote_sha != self._state.get("last_remote_sha"):
                    self._state.update(ready_to_deploy=False, last_verify_report={}, last_run_summary="",
                                       last_ai_resolved_files=[], last_ai_model="")
                local_ver = _read_version_file(self.app_root)
                version_rel = _version_relation(local_ver, remote_ver)
                same_ver_diff = bool(version_rel == "same" and remote_diff_count > 0)
                same_ver_summary = (
                    _build_same_version_summary(
                        local_version=local_ver,
                        diff_count=remote_diff_count,
                        behind_count=behind_count,
                        ahead_count=ahead_count,
                    )
                    if same_ver_diff
                    else ""
                )
                self._state["last_remote_sha"] = remote_sha
                self._state["remote_version"] = remote_ver
                self._state["local_version"] = local_ver
                self._state["behind_count"] = behind_count
                self._state["ahead_count"] = ahead_count
                self._state["local_changed_files"] = local_changed_files
                self._state["remote_diff_files"] = remote_diff_files
                self._state["remote_diff_count"] = remote_diff_count
                self._state["pending_commits"] = pending
                self._state["last_error"] = ""
                self._state["last_troubleshoot"] = {}
                reason = _version_block(local_ver, remote_ver)
                if reason:
                    self._state.update(status="version_blocked", stage="version_blocked",
                                       stage_message=reason, ready_to_deploy=False, last_verify_report={})
                elif behind_count and self._state.get("ready_to_deploy"):
                    self._state.update(status="ready_to_deploy", stage="ready_to_deploy",
                                       stage_message="已验证此提交，等待确认部署")
                elif behind_count > 0 and ahead_count > 0:
                    self._state["status"] = "update_available"
                    self._state["stage"] = "update_available"
                    if same_ver_diff:
                        self._state["stage_message"] = (
                            f"同版本（v{local_ver}）代码双向不一致（共 {remote_diff_count} 个受管文件差异），"
                            "同版本本地优先级更高，可将远端同步为本地代码"
                        )
                    else:
                        ver_part = f"（远端 v{remote_ver}）" if remote_ver else ""
                        self._state["stage_message"] = (
                            f"本地有 {len(local_changed_files)} 个未推送改动，同时上游有 {behind_count} 条新提交{ver_part}"
                        )
                elif behind_count > 0:
                    self._state["status"] = "update_available"
                    self._state["stage"] = "update_available"
                    if same_ver_diff:
                        self._state["stage_message"] = (
                            f"同版本（v{local_ver}）代码不一致：远端有 {behind_count} 条不同提交（{remote_diff_count} 个受管文件差异），"
                            "可部署远端或以本地优先将远端同步为本地代码"
                        )
                    else:
                        ver_part = f"（v{remote_ver}）" if remote_ver else ""
                        self._state["stage_message"] = f"检测到 {behind_count} 条上游新提交{ver_part}"
                elif ahead_count > 0:
                    self._state["status"] = "local_ahead"
                    self._state["stage"] = "local_ahead"
                    if same_ver_diff:
                        self._state["stage_message"] = (
                            f"同版本（v{local_ver}）代码不一致：本地有 {remote_diff_count} 个受管文件改动尚未推送，"
                            "可将远端同步为本地代码"
                        )
                    else:
                        self._state["stage_message"] = (
                            f"本地有 {len(local_changed_files)} 个受管文件改动尚未推送到 GitHub"
                        )
                    self._state["ready_to_deploy"] = False
                else:
                    self._state["status"] = "up_to_date"
                    self._state["stage"] = "up_to_date"
                    self._state["stage_message"] = "当前已是仓库最新版本"
                    self._state["ready_to_deploy"] = False
                self._save_state()
                return {
                    "ok": True,
                    "has_update": behind_count > 0 and not reason,
                    "version_block": reason,
                    "version_relation": version_rel,
                    "same_version_code_diff": same_ver_diff,
                    "local_priority_sync_available": bool(same_ver_diff),
                    "same_version_summary": same_ver_summary,
                    "behind_count": behind_count,
                    "ahead_count": ahead_count,
                    "local_changed_files": local_changed_files,
                    "remote_diff_files": remote_diff_files,
                    "remote_diff_count": remote_diff_count,
                    "local_version": local_ver,
                    "remote_version": remote_ver,
                    "remote_sha": remote_sha[:10],
                    "repo_url": git_url,
                    "repo_slug": slug,
                    "branch": branch,
                    "pending_commits": pending,
                }
            except Exception as err:
                err_msg = _redact_token(str(err), settings.github_token)
                tb = getattr(err, "troubleshoot", None) or build_update_troubleshoot(err_msg)
                self._state["last_checked_at"] = time.time()
                self._state["last_error"] = err_msg
                self._state["last_troubleshoot"] = tb
                self._state.update(status="error", stage="error", ready_to_deploy=False,
                                   last_remote_sha="", behind_count=0, pending_commits=[])
                self._state["stage_message"] = f"检查更新失败：{err_msg[:180]}"
                self._save_state()
                return {"ok": False, "error": err_msg, "troubleshoot": tb, "has_update": False}

    def _build_conflict_merge_prompt(
        self,
        *,
        rel_path: str,
        conflicted_text: str,
        ours_text: str,
        theirs_text: str,
        commits: list[dict[str, str]],
    ) -> str:
        commits_block = "\n".join(f"- {c['short_sha']} {c['subject']}" for c in commits[:10]) or "（无提交说明）"
        extra_ctx = ""
        if len(conflicted_text) < 28000 and len(ours_text) < 28000 and len(theirs_text) < 28000:
            extra_ctx = (
                "\n## 参考：本地当前版本（OURS）\n```text\n"
                + ours_text
                + "\n```\n\n## 参考：上游最新版本（THEIRS）\n```text\n"
                + theirs_text
                + "\n```\n"
            )
        return (
            f"你是资深 Python/Web 工程师，正在为 dafeiyu-lite 执行自动三路代码合并，冲突文件：`{rel_path}`。\n"
            "合并目标：\n"
            "1. **完整合入上游（THEIRS）所有新增功能、Bug 修复、版本号与接口改进**；\n"
            "2. **同时保留本地（OURS）独有的定制功能和改动**，两者智能融合不互相覆盖；\n"
            "3. 严禁保留任何 git 冲突标记（`<<<<<<<`、`=======`、`>>>>>>>`）；\n"
            "4. 遵守项目约束：零外链 CDN、零 `blob:`/`createObjectURL`、零内联 `onclick=`、零 `transition: all`、不引入重型依赖；\n"
            "5. **只输出合并后的完整文件内容**，包裹在单个三重反引号代码块内，不要附带额外解释文字。\n\n"
            f"## 本次上游新提交摘要\n{commits_block}\n\n"
            f"## 带冲突标记的文件内容（`{rel_path}`）\n```text\n{conflicted_text}\n```\n"
            f"{extra_ctx}"
        )

    def _build_repair_prompt(
        self,
        *,
        rel_path: str,
        file_content: str,
        verify_error: str,
    ) -> str:
        return (
            f"你是资深 Python/Web 工程师。dafeiyu-lite 自动合并后在上线前门禁校验中报错，请修复文件 `{rel_path}`。\n"
            "要求：\n"
            "1. 仅修复导致校验失败的语法、导入、DOM ID 或逻辑合并残留问题，不要删掉刚合入的新功能；\n"
            "2. **只输出修复后的完整文件内容**，包裹在单个三重反引号代码块内，不要输出多余说明。\n\n"
            f"## 门禁校验报错日志\n```text\n{verify_error[:4000]}\n```\n\n"
            f"## 当前文件内容（`{rel_path}`）\n```text\n{file_content}\n```\n"
        )

    def _validate_resolved_file(self, rel_path: str, content: str) -> None:
        if not content.strip():
            raise SelfUpdateError(f"模型对 `{rel_path}` 返回空内容")
        if _has_conflict_markers(content):
            raise SelfUpdateError(f"模型合并后的 `{rel_path}` 仍残留 git 冲突标记")
        ext = Path(rel_path).suffix.lower()
        if ext == ".py":
            try:
                ast.parse(content, filename=rel_path)
            except SyntaxError as err:
                raise SelfUpdateError(f"模型合并后的 `{rel_path}` 存在 Python 语法错误：{err}") from err
        elif ext == ".json":
            try:
                json.loads(content)
            except json.JSONDecodeError as err:
                raise SelfUpdateError(f"模型合并后的 `{rel_path}` 不是合法 JSON：{err}") from err

    async def _resolve_conflicts(
        self,
        *,
        commits: list[dict[str, str]],
        allow_web_auth_update: bool,
    ) -> tuple[list[str], str]:
        """自动解决 staging 仓库中所有冲突文件，返回 `(ai_resolved_files, used_model)`。"""
        _, out, _ = await self._run_git(["diff", "--name-only", "--diff-filter=U"], cwd=self.repo_dir)
        conflict_files = [line.strip() for line in out.splitlines() if line.strip()]
        if not conflict_files:
            return [], ""
        if len(conflict_files) > MAX_CONFLICT_FILES_PER_RUN:
            raise SelfUpdateError(
                f"冲突文件过多（{len(conflict_files)} 个，上限 {MAX_CONFLICT_FILES_PER_RUN} 个），已中止自动合并以保护线上代码"
            )

        ai_resolved: list[str] = []
        used_model = ""

        for idx, rel in enumerate(conflict_files, start=1):
            norm_rel = rel.replace("\\", "/")
            # 保护文件直接保留本地（ours）
            if is_protected_rel_path(norm_rel, allow_web_auth_update=allow_web_auth_update):
                await self._run_git(["checkout", "--ours", "--", rel], cwd=self.repo_dir, check=False)
                await self._run_git(["add", "--", rel], cwd=self.repo_dir, check=False)
                continue

            ext = Path(norm_rel).suffix.lower()
            if ext in BINARY_EXTS:
                await self._run_git(["checkout", "--theirs", "--", rel], cwd=self.repo_dir, check=False)
                await self._run_git(["add", "--", rel], cwd=self.repo_dir, check=False)
                continue

            rc_o, ours_text, _ = await self._run_git(["show", f":2:{rel}"], cwd=self.repo_dir, check=False)
            rc_t, theirs_text, _ = await self._run_git(["show", f":3:{rel}"], cwd=self.repo_dir, check=False)

            # 确定性处理 VERSION 与 changelog.json（零误删风险）
            if norm_rel == "VERSION" and rc_o == 0 and rc_t == 0:
                (self.repo_dir / rel).write_text(merge_version_texts(ours_text, theirs_text), encoding="utf-8")
                await self._run_git(["add", "--", rel], cwd=self.repo_dir)
                continue
            if norm_rel == "dafeiyu_lite/web_assets/changelog.json" and rc_o == 0 and rc_t == 0:
                try:
                    merged_cl = merge_changelog_json_texts(ours_text, theirs_text)
                    (self.repo_dir / rel).write_text(merged_cl, encoding="utf-8")
                    await self._run_git(["add", "--", rel], cwd=self.repo_dir)
                    continue
                except Exception:
                    pass

            # 删除/修改冲突：若上游新增或更新、本地无，则采纳上游
            if rc_o != 0 and rc_t == 0:
                await self._run_git(["checkout", "--theirs", "--", rel], cwd=self.repo_dir)
                await self._run_git(["add", "--", rel], cwd=self.repo_dir)
                continue
            if rc_o == 0 and rc_t != 0:
                await self._run_git(["checkout", "--ours", "--", rel], cwd=self.repo_dir)
                await self._run_git(["add", "--", rel], cwd=self.repo_dir)
                continue

            # 普通代码/文本冲突：调用模型智能融合
            if self.llm_complete is None:
                raise SelfUpdateError(f"文件 `{rel}` 存在代码冲突，但当前未注入模型融合后端")
            file_path = self.repo_dir / rel
            conflicted_text = file_path.read_text(encoding="utf-8", errors="replace")
            if len(conflicted_text) > MAX_FILE_LLM_CHARS:
                raise SelfUpdateError(
                    f"冲突文件 `{rel}` 体积过大（{len(conflicted_text)} 字符），超出单次模型安全融合上限"
                )

            self._set_stage(
                "ai_merging",
                f"正在调用模型智能融合冲突文件（{idx}/{len(conflict_files)}）：{rel}",
            )
            prompt = self._build_conflict_merge_prompt(
                rel_path=norm_rel,
                conflicted_text=conflicted_text,
                ours_text=ours_text if rc_o == 0 else "",
                theirs_text=theirs_text if rc_t == 0 else "",
                commits=commits,
            )
            raw_out, mdl = await self.llm_complete(prompt, "merge_conflict")
            if mdl:
                used_model = mdl
            merged_content = _extract_code_block(raw_out)
            self._validate_resolved_file(norm_rel, merged_content)
            if not merged_content.endswith("\n"):
                merged_content += "\n"
            file_path.write_text(merged_content, encoding="utf-8")
            await self._run_git(["add", "--", rel], cwd=self.repo_dir)
            ai_resolved.append(norm_rel)

        return ai_resolved, used_model

    def _auth_matches(self) -> bool:
        live, staged = self.app_root / WEB_AUTH_REL_PATH, self.repo_dir / WEB_AUTH_REL_PATH
        if live.is_symlink() or staged.is_symlink():
            return False
        return ((not live.exists() and not staged.exists()) or
                (live.is_file() and staged.is_file() and file_hash(live) == file_hash(staged)))

    async def _verify_staging(self, *, run_unit_tests: bool) -> dict[str, Any]:
        """上线前四重校验门禁：Python 字节码、前端 DOM/CSP/Changelog、Node JS 语法、核心单元测试。"""
        checks: list[dict[str, Any]] = []
        error_lines: list[str] = []

        # 删除校验目标不能成为通过校验的方式。
        required = ("VERSION", "dafeiyu_lite/__init__.py", "dafeiyu_lite/bot.py",
                    "dafeiyu_lite/web_assets/index.html", "dafeiyu_lite/web_assets/styles.css",
                    "dafeiyu_lite/web_assets/app.js", "dafeiyu_lite/web_assets/changelog.json",
                    "data/persona_v2.example.md", "data/group_reply_schema.json", "data/stickers_manifest.json",
                    "dafeiyu_lite/update_recovery.py", "dafeiyu_lite/sticker_seed_v50.json", "extensions/catalog.json")
        missing = [rel for rel in required if (self.app_root / rel).is_file() and not (self.repo_dir / rel).is_file()]
        if missing:
            error_lines.append("缺少必要文件 " + "、".join(missing))
        if run_unit_tests and (self.app_root / "tests").is_dir() and not any((self.repo_dir / "tests").glob("test_*.py")):
            error_lines.append("待部署版本缺少测试")
        if not self._auth_matches():
            error_lines.append("登录鉴权模块与部署目录不一致，需人工核对，未覆盖任何文件")
        init_py = self.repo_dir / "dafeiyu_lite" / "__init__.py"
        if init_py.is_file():
            try:
                module = ast.parse(init_py.read_text(encoding="utf-8"))
                version = next((n.value.value for n in module.body if isinstance(n, ast.Assign)
                                and isinstance(n.value, ast.Constant)
                                and any(isinstance(t, ast.Name) and t.id == "__version__" for t in n.targets)), None)
                if version != _read_version_file(self.repo_dir):
                    error_lines.append("程序版本与 VERSION 不一致")
            except SyntaxError:
                pass  # 交给 compileall 提供详细行号
        if error_lines:
            detail = "；".join(error_lines)
            return {"ok": False, "checks": [{"name": "integrity", "ok": False, "detail": detail}],
                    "error_summary": detail}

        # 1. Python 字节码全量编译校验
        compile_targets = [
            str(self.repo_dir / p)
            for p in ("dafeiyu_lite", "extensions")
            if (self.repo_dir / p).exists()
        ]
        if compile_targets:
            rc, out, err = await self._run_cmd(
                [sys.executable, "-m", "compileall", "-q", *compile_targets],
                cwd=self.repo_dir,
                timeout_sec=45.0,
            )
            ok = rc == 0
            detail = "Python 语法校验通过" if ok else ((err or out).strip()[:800] or f"compileall exit={rc}")
            checks.append({"name": "py_compile", "ok": ok, "detail": detail})
            if not ok:
                error_lines.append(f"[py_compile] {detail}")

        # 2. 前端 DOM ID / CSP / Changelog 静态完整性校验
        web_dir = self.repo_dir / "dafeiyu_lite" / "web_assets"
        if (web_dir / "index.html").is_file() and (web_dir / "app.js").is_file():
            try:
                html = (web_dir / "index.html").read_text(encoding="utf-8")
                js = (web_dir / "app.js").read_text(encoding="utf-8")
                css = (web_dir / "styles.css").read_text(encoding="utf-8") if (web_dir / "styles.css").is_file() else ""
                all_ids = set(re.findall(r'id="([^"]+)"', html)) | set(re.findall(r'id="([^"]+)"', js))
                js_ids = set(re.findall(r"\$\('([^']+)'\)", js))
                missing = sorted(js_ids - all_ids)
                if missing:
                    raise ValueError(f"缺失 DOM ID：{missing[:8]}")
                if "createObjectURL" in js or "blob:" in js:
                    raise ValueError("app.js 违反严格 CSP（包含 createObjectURL 或 blob:）")
                if "transition: all" in css:
                    raise ValueError("styles.css 包含禁止的 transition: all")
                cl_path = web_dir / "changelog.json"
                if cl_path.is_file():
                    cl_new = json.loads(cl_path.read_text(encoding="utf-8"))
                    new_versions = {entry["version"] for entry in cl_new["releases"]}
                    if cl_new.get("current_version") != _read_version_file(self.repo_dir):
                        raise ValueError("更新记录与 VERSION 不一致")
                    live_cl = self.app_root / "dafeiyu_lite" / "web_assets" / "changelog.json"
                    if live_cl.is_file():
                        previous = json.loads(live_cl.read_text(encoding="utf-8"))
                        if any(entry["version"] not in new_versions for entry in previous["releases"]):
                            raise ValueError("changelog.json 缺少历史版本")
                checks.append({"name": "frontend_static", "ok": True, "detail": f"DOM/CSP 静态校验通过（{len(all_ids)} IDs）"})
            except Exception as err:
                checks.append({"name": "frontend_static", "ok": False, "detail": str(err)})
                error_lines.append(f"[frontend_static] {err}")

        # 3. Node JS 语法校验（若系统已安装 node）
        node_bin = shutil.which("node")
        if node_bin and web_dir.is_dir():
            js_files = sorted(web_dir.glob("*.js"))
            js_ok = True
            js_errs: list[str] = []
            for jf in js_files:
                rc, out, err = await self._run_cmd([node_bin, "--check", str(jf)], cwd=self.repo_dir, timeout_sec=15.0)
                if rc != 0:
                    js_ok = False
                    js_errs.append(f"{jf.name}: {(err or out).strip()[:300]}")
            detail = f"JS 语法校验通过（{len(js_files)} 个脚本）" if js_ok else "；".join(js_errs)
            checks.append({"name": "node_check", "ok": js_ok, "detail": detail})
            if not js_ok:
                error_lines.append(f"[node_check] {detail}")

        # 4. 自动化单元测试门禁
        if not error_lines and run_unit_tests and (self.repo_dir / "tests").is_dir():
            if self.unit_test_args is not None:
                cmd = [sys.executable, *self.unit_test_args]
            else:
                cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
            rc, out, err = await self._run_cmd(
                cmd,
                cwd=self.repo_dir,
                timeout_sec=360.0,
                env_extra={"PYTHONPATH": str(self.repo_dir), "PYTHONDONTWRITEBYTECODE": "1"},
            )
            ok = rc == 0
            combined = (err.strip() + "\n" + out.strip()).strip()
            last_lines = "\n".join(combined.splitlines()[-15:]) if combined else f"exit={rc}"
            checks.append({
                "name": "unit_tests",
                "ok": ok,
                "detail": "自动化单元测试全部通过" if ok else last_lines[:1000],
            })
            if not ok:
                error_lines.append(f"[unit_tests] {last_lines[:1200]}")

        if not checks:
            error_lines.append("暂存目录没有可验证的代码")
        all_ok = not error_lines and all(c["ok"] for c in checks)
        return {
            "ok": all_ok,
            "checks": checks,
            "error_summary": "\n".join(error_lines)[:2500],
        }

    def _guess_broken_files(self, verify_error: str, candidate_files: list[str]) -> list[str]:
        found: list[str] = []
        # 1. 优先匹配刚刚由模型融合过的冲突文件（按完整路径、文件名或模块 stem）
        for rel in candidate_files:
            p = Path(rel)
            if rel in verify_error or p.name in verify_error or (len(p.stem) >= 4 and p.stem in verify_error):
                if rel not in found:
                    found.append(rel)
        # 2. 从 Traceback 中提取非测试源码文件（优先修源码而非删改测试）
        test_hits: list[str] = []
        for m in re.finditer(r"([A-Za-z0-9_./\\-]+\.(?:py|js|css|html|json))", verify_error):
            raw = m.group(1).replace("\\", "/")
            for top in ("dafeiyu_lite/", "extensions/", "tests/"):
                idx = raw.find(top)
                if idx != -1:
                    rel = raw[idx:]
                    if (self.repo_dir / rel).is_file():
                        if top == "tests/":
                            if rel not in test_hits:
                                test_hits.append(rel)
                        elif rel not in found:
                            found.append(rel)
        # 3. 若刚做过 AI 合并但报错只指向测试文件，优先把被 AI 合并的源码放前面修复（绝不轻易删改测试）
        if not found and candidate_files:
            for rel in candidate_files:
                if not rel.startswith("tests/") and rel not in found:
                    found.append(rel)
        if not found:
            found.extend(test_hits)
        return found[:3]

    async def _summarize_changes_with_llm(self, commits: list[dict[str, str]], ai_resolved: list[str]) -> tuple[str, str]:
        if self.llm_complete is None:
            titles = "；".join(c["subject"] for c in commits[:3])
            return f"已合入 {len(commits)} 条更新：{titles}"[:240], ""
        commits_txt = "\n".join(f"- {c['short_sha']} {c['subject']}" for c in commits[:12])
        conflict_note = f"\nAI 智能融合冲突文件：{', '.join(ai_resolved)}" if ai_resolved else "\n全部文件干净三路合并，无代码冲突。"
        prompt = (
            "你是大肥鱼自更新播报助手。请根据以下 GitHub 上游提交记录，用 2~3 句简洁自然的中文概括本次新增了哪些功能或修复（总字数不超过 140 字，不要 markdown 标题，不要代码围栏）：\n"
            f"{commits_txt}{conflict_note}"
        )
        try:
            text, mdl = await self.llm_complete(prompt, "summarize")
            clean = re.sub(r"\s+", " ", (text or "").strip())
            if clean:
                return clean[:220], mdl
        except Exception as err:
            logger.debug("自更新模型摘要生成跳过: %s", err)
        titles = "；".join(c["subject"] for c in commits[:3])
        return f"已合入 {len(commits)} 条更新：{titles}"[:240], ""

    def _create_live_backup(self, *, max_backups: int = 2, allow_web_auth_update: bool = False) -> Path:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        ver = re.sub(r"[^0-9A-Za-z._-]", "", _read_version_file(self.app_root)) or "unknown"
        ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        backup_path = self.backups_dir / f"backup-{ts}-v{ver}-{secrets.token_hex(4)}.tar.gz"
        live_files = _iter_managed_files(self.app_root, allow_web_auth_update=allow_web_auth_update)
        tmp = backup_path.with_suffix(".tmp")
        try:
            with tarfile.open(tmp, "w:gz") as tf:
                for rel, abs_p in sorted(live_files.items()):
                    tf.add(abs_p, arcname=rel)
            tmp.chmod(0o600)
            os.replace(tmp, backup_path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

        # 仅保留最近 max_backups 份备份，防止挤占轻量服务器磁盘
        existing = sorted(self.backups_dir.glob("backup-*.tar.gz"), key=lambda x: x.stat().st_mtime, reverse=True)
        for old in existing[max(1, int(max_backups)):]:
            try:
                old.unlink()
            except OSError:
                pass
        return backup_path

    def _sync_staging_to_live(self, *, backup: Path, removed_paths: list[str],
                              expected_live: dict[str, str], expected_candidate: dict[str, str]) -> dict[str, int]:
        """只替换变化的受管文件。失败时按部署前快照恢复，并清理本轮新增文件。"""
        staging = _iter_managed_files(self.repo_dir)
        live = _iter_managed_files(self.app_root)
        fingerprints = {rel: file_hash(src) for rel, src in staging.items()}
        if fingerprints != expected_candidate:
            raise SelfUpdateError("校验过程中暂存代码发生变化，请重新验证")
        if not self._auth_matches():
            raise SelfUpdateError("登录鉴权模块在校验后发生变化，已停止部署")
        current = {rel: file_hash(src) for rel, src in live.items()}
        if current != expected_live:
            raise SelfUpdateError("校验过程中本地代码发生变化，已保留本地修改，请重新同步")
        written = {}
        removed = 0
        try:
            for rel, src in staging.items():
                if current.get(rel) == fingerprints[rel]:
                    continue
                _sync_file_atomic(src, self.app_root / rel)
                written[rel] = fingerprints[rel]
            # 首次更新也按合并结果清理已下线文件，无关的本地路径保持不变。
            for rel in removed_paths:
                if rel in live and rel not in staging:
                    live[rel].unlink()
                    removed += 1
            write_json(self.manifest_path, fingerprints)
        except Exception:
            restore_backup(self.app_root, backup, self.manifest_path, written=written)
            raise
        return {"written": len(written), "removed": removed}

    def _restart_supported(self, restart_command: str) -> bool:
        # 只允许安装器提供的固定 systemd 操作，不执行旧插件曾保存的任意重启命令。
        return (restart_command == DEFAULT_RESTART_COMMAND and os.environ.get("DAFEIYU_MANAGED_UPDATES") == "1"
                and self.updater_dir == self.app_root / "runtime" / "updater"
                and self.webui_host in ("127.0.0.1", "localhost", "0.0.0.0")
                and Path("/etc/systemd/system/dafeiyu-lite-update.path").is_file()
                and Path("/etc/systemd/system/dafeiyu-lite-update.service").is_file()
                and bool(shutil.which("systemctl")))

    async def _restart_ready(self, settings: UpdateSettings) -> bool:
        if not settings.auto_restart or not self._restart_supported(settings.restart_command):
            return False
        rc, _, _ = await self._run_cmd(["systemctl", "is-active", "--quiet", "dafeiyu-lite-update.path"],
                                       timeout_sec=8)
        return rc == 0

    async def request_rsi_restart(self, *, proposal_id: str, backup_dir: Path, rollback: bool) -> bool:
        """复用受管路径单元。未配置、正在对话或已有重启请求时只保存文件。"""
        lab = self.app_root / "runtime" / "rsi_lab"
        request_path = self.updater_dir / "restart.request"
        if (backup_dir.parent != lab / "deploy_backups" or request_path.exists()
                or self.chat_busy() or not await self._restart_ready(UpdateSettings())):
            return False
        request = {
            "kind": "rsi", "operation": secrets.token_hex(12), "proposal_id": proposal_id,
            "action": "rollback" if rollback else "deploy", "backup": backup_dir.name,
            "manifest_hash": file_hash(backup_dir / "manifest.json"), "expected": _read_version_file(self.app_root),
            "port": self.webui_port, "boot": self.boot_id,
        }
        files = update_recovery._rsi_files(self.app_root, request)
        if (self.chat_busy() or request_path.exists()
                or any(file_hash(dst) != (old if rollback else new) for _, dst, old, new in files)):
            return False
        self.updater_dir.mkdir(parents=True, exist_ok=True)
        _sync_file_atomic(Path(update_recovery.__file__), self.watchdog_path)
        state = {key: request[key] for key in ("operation", "proposal_id", "action")}
        write_json(lab / "restart.json", dict(state, state="restarting", updated_at=time.time(),
                                              message="正在等待服务重启与健康检查"))
        try:
            write_json(request_path, request)
        except OSError:
            write_json(lab / "restart.json", dict(state, state="manual", updated_at=time.time(),
                                                  message="未能发起自动重启，请手动确认服务状态"))
            return False
        return True

    def _spawn_restart_watchdog(self, *, backup_path: Path, restart_command: str,
                                recovering: bool = False) -> tuple[bool, str]:
        if not self._restart_supported(restart_command):
            return False, "当前部署未启用独立的恢复服务，请手动重启"
        try:
            write_json(self.updater_dir / "restart.request", {
                "backup": backup_path.name, "expected": _read_version_file(self.app_root),
                "port": self.webui_port, "boot": self.boot_id, "recovering": recovering,
            })
            return True, "systemd-path"
        except OSError as err:
            return False, str(err)


    async def _check_push_safety(self, branch: str) -> list[str]:
        """推送到 GitHub 前的双重隐私与边界门禁：只允许受管代码且严禁包含凭据密钥。"""
        _, files_out, _ = await self._run_git(
            ["diff", "--name-only", f"origin/{branch}..HEAD"], cwd=self.repo_dir,
        )
        changed = [line.strip() for line in files_out.splitlines() if line.strip()]
        blocked = [rel for rel in changed if is_protected_rel_path(rel, allow_web_auth_update=False)]
        if blocked:
            raise SelfUpdateError(
                f"检测到受保护文件（{'、'.join(blocked[:5])}），已拦截推送到 GitHub",
                troubleshoot=build_update_troubleshoot("推送到 GitHub 失败：包含受保护路径", conflict_files=blocked),
            )
        rc_d, diff_txt, _ = await self._run_git(
            ["diff", "--unified=0", f"origin/{branch}..HEAD"], cwd=self.repo_dir, check=False,
        )
        if rc_d == 0 and diff_txt:
            added_lines = [line[1:] for line in diff_txt.splitlines() if line.startswith("+") and not line.startswith("+++")]
            added_blob = "\n".join(added_lines)
            for label, pat in _SECRET_PUSH_PATTERNS:
                if pat.search(added_blob):
                    raise SelfUpdateError(
                        f"待推送变更中检测到疑似敏感凭据（{label}），已拦截推送到 GitHub",
                        troubleshoot=build_update_troubleshoot("推送到 GitHub 失败：检测到敏感凭据"),
                    )
        return changed

    async def run_update(
        self,
        settings: UpdateSettings,
        *,
        apply_deploy: bool = True,
        trigger: str = "manual",
        expected_sha: str = "",
        prefer_upstream_on_conflict: bool = False,
        conflict_strategy: str = "abort",
        push_to_github: bool = False,
        sync_remote_to_local: bool = False,
    ) -> dict[str, Any]:
        """执行完整更新流水线：检查 -> 三路合并/同版本本地优先同步 -> 模型解冲突/对齐 -> 门禁校验与自修 -> 备份部署 -> 可选推送回 GitHub -> 看门狗重启。"""
        if self._lock.locked() or self._rsi_restarting():
            return {"ok": False, "error": "已有更新任务正在执行，请稍候查看进度"}

        strategy = str(conflict_strategy or "abort").strip().lower()
        if prefer_upstream_on_conflict and strategy == "abort":
            strategy = "prefer_upstream"
        if strategy not in VALID_CONFLICT_STRATEGIES:
            return {"ok": False, "error": "无效的冲突处理策略"}

        scheduled = trigger == "auto_schedule"
        local_priority_sync = bool(sync_remote_to_local or (strategy == "prefer_local" and push_to_github))
        if strategy == "prefer_local" and not local_priority_sync:
            return {"ok": False, "error": "本地优先策略仅用于将远端仓库同步为本地代码，请启用推送至远端"}
        if local_priority_sync and scheduled:
            return {"ok": False, "error": "定时任务不允许自动执行本地优先同步远端，请在控制台手动确认"}
        if local_priority_sync and prefer_upstream_on_conflict:
            return {"ok": False, "error": "冲突策略冲突：不能同时选择远端优先与本地优先"}
        if local_priority_sync:
            strategy = "prefer_local"
            push_to_github = True

        allow_push = bool(push_to_github and not scheduled)
        allow_upstream_align = bool(strategy == "prefer_upstream" and trigger == "webui")
        can_ask_model = bool(
            not scheduled
            and not local_priority_sync
            and self.llm_complete is not None
            and (trigger != "webui" or strategy == "ai_merge")
        )
        if allow_push and not settings.github_token and not self.allow_local_repos:
            err_msg = "推送到 GitHub 需要先在「同步设置」填写具备写入权限的 GitHub Token"
            tb = build_update_troubleshoot(err_msg)
            self._state["last_error"] = err_msg
            self._state["last_troubleshoot"] = tb
            self._save_state()
            return {"ok": False, "error": err_msg, "troubleshoot": tb}

        t0 = time.perf_counter()
        async with self._lock:
            if local_priority_sync and self._state.get("status") in ("restart_failed", "rollback_failed"):
                return {"ok": False, "error": "服务处于重启或回滚异常状态，请先恢复服务状态后再同步到远端"}
            self._state.update(running=True, last_error="", last_troubleshoot={}, ready_to_deploy=False, last_verify_report={})
            self._set_stage(
                "checking",
                "正在拉取远端最新提交并准备同版本本地优先校验…" if local_priority_sync else "正在连接 GitHub 仓库拉取最新代码…",
                status="running",
            )

            pre_merge_sha = ""
            deployed = False
            try:
                git_url, slug, branch = await self._ensure_staging_repo(settings)
                live_snapshot = await self._sync_live_into_staging_branch(
                    allow_web_auth_update=False
                )
                _, pre_merge_sha, _ = await self._run_git(["rev-parse", "HEAD"], cwd=self.repo_dir)
                pre_merge_sha = pre_merge_sha.strip()
                _, remote_sha, _ = await self._run_git(["rev-parse", f"origin/{branch}"], cwd=self.repo_dir)
                remote_sha = remote_sha.strip()
                rc_rv, rv_out, _ = await self._run_git(["show", f"origin/{branch}:VERSION"], cwd=self.repo_dir, check=False)
                remote_ver = rv_out.strip() if rc_rv == 0 else ""

                if expected_sha and remote_sha != expected_sha:
                    self._state.update(last_remote_sha="", pending_commits=[], behind_count=0)
                    raise SelfUpdateError("远端提交已变化，请重新检查并确认后再同步")

                pending = await self._list_pending_commits(branch, limit=15)
                _, cnt_out, _ = await self._run_git(
                    ["rev-list", "--count", f"local-live..origin/{branch}"], cwd=self.repo_dir
                )
                behind_count = int((cnt_out or "0").strip() or "0")
                _, ahead_out, _ = await self._run_git(
                    ["rev-list", "--count", f"origin/{branch}..local-live"], cwd=self.repo_dir
                )
                ahead_count = int((ahead_out or "0").strip() or "0")
                all_remote_diff_files = await self._diff_managed_files_vs_remote(branch)
                remote_diff_count = len(all_remote_diff_files)
                remote_diff_files = all_remote_diff_files[:20]
                local_changed_files: list[str] = []
                if ahead_count > 0:
                    local_changed_files = list(remote_diff_files)
                    if not local_changed_files:
                        ahead_count = 0

                local_ver = _read_version_file(self.app_root)
                version_rel = _version_relation(local_ver, remote_ver)
                # Only a strictly outbound fast-forward can publish a newer local version in normal mode.
                local_newer_for_push = bool(allow_push and ahead_count > 0 and behind_count == 0
                                            and _VERSION_RE.fullmatch(local_ver) and _VERSION_RE.fullmatch(remote_ver))
                reason = _version_block(local_ver, remote_ver)
                if local_priority_sync:
                    if version_rel in ("invalid", "unknown"):
                        raise SelfUpdateError("本地或远端版本缺失或无效，无法执行本地优先同步，请核对 VERSION")
                    if version_rel == "remote_newer":
                        raise SelfUpdateError(
                            f"远端版本 v{remote_ver} 高于当前本地版本 v{local_ver}，不允许以低版本本地代码覆盖高版本远端仓库"
                        )
                elif reason and not local_newer_for_push:
                    self._state.update(last_remote_sha=remote_sha, remote_version=remote_ver,
                                       local_version=local_ver, behind_count=behind_count, ahead_count=ahead_count,
                                       remote_diff_files=remote_diff_files, remote_diff_count=remote_diff_count)
                    raise SelfUpdateError(reason)
                if scheduled and apply_deploy and self._auto_deploy_blocker(settings):
                    raise SelfUpdateError(self._auto_deploy_blocker(settings))
                _iter_managed_files(self.repo_dir)

                self._state["last_checked_at"] = time.time()
                self._state["last_remote_sha"] = remote_sha
                self._state["remote_version"] = remote_ver
                self._state["behind_count"] = behind_count
                self._state["ahead_count"] = ahead_count
                self._state["local_changed_files"] = local_changed_files
                self._state["remote_diff_files"] = remote_diff_files
                self._state["remote_diff_count"] = remote_diff_count
                self._state["pending_commits"] = pending

                if local_priority_sync and remote_diff_count == 0:
                    self._state["running"] = False
                    self._state["ready_to_deploy"] = False
                    self._set_stage("up_to_date", "本地受管代码与远端一致，无需同步", status="up_to_date")
                    return {
                        "ok": True,
                        "updated": False,
                        "deployed": False,
                        "pushed": False,
                        "message": "本地受管代码与远端一致，无需同步",
                        "local_version": local_ver,
                    }

                if not local_priority_sync and behind_count == 0 and (not allow_push or ahead_count == 0):
                    self._state["running"] = False
                    self._state["ready_to_deploy"] = False
                    self._set_stage("up_to_date", "当前代码已是仓库最新版本，无需合并", status="up_to_date")
                    return {
                        "ok": True,
                        "updated": False,
                        "deployed": False,
                        "pushed": False,
                        "message": "当前已是最新版本，无需更新",
                        "local_version": _read_version_file(self.app_root),
                    }

                if scheduled and apply_deploy:
                    rc, _, _ = await self._run_git(["diff", "--quiet", "HEAD", remote_sha, "--", "requirements.txt"],
                                                   cwd=self.repo_dir, check=False)
                    if rc:
                        raise SelfUpdateError("依赖清单有变化，请确认依赖安装后再手动部署")
                # 阶段 2：在隔离分支 merge-candidate 构建目标代码树（保持 local-live 纯净）
                ai_resolved: list[str] = []
                used_model = ""
                if local_priority_sync:
                    merge_mode = "local_priority_sync"
                    self._set_stage(
                        "merging",
                        f"正在基于远端最新提交 ({remote_sha[:8]}) 构建本地优先同步提交（{remote_diff_count} 个受管文件差异）…",
                    )
                    # 在远端 HEAD 之上生成干净的线性提交（严禁 force-push 或改写历史），仅同步受管文件
                    await self._run_git(["checkout", "-B", "merge-candidate", f"origin/{branch}"], cwd=self.repo_dir)
                    await self._run_git(["clean", "-fd"], cwd=self.repo_dir, check=False)
                    live_snapshot = await asyncio.to_thread(self._copy_live_files, False)
                    _, st_local_sync, _ = await self._run_git(["status", "--porcelain"], cwd=self.repo_dir)
                    if not st_local_sync.strip():
                        await self._run_git(["checkout", "local-live"], cwd=self.repo_dir, check=False)
                        self._state["running"] = False
                        self._state["ready_to_deploy"] = False
                        self._set_stage("up_to_date", "本地受管代码与远端一致，无需同步", status="up_to_date")
                        return {
                            "ok": True,
                            "updated": False,
                            "deployed": False,
                            "pushed": False,
                            "message": "本地受管代码与远端一致，无需同步",
                            "local_version": local_ver,
                        }
                    await self._run_git(["add", "-A"], cwd=self.repo_dir)
                    commit_msg = (
                        f"chore(sync): 同版本本地优先同步至远端 (v{local_ver}, based on {remote_sha[:8]})"
                        if version_rel == "same"
                        else f"chore(sync): 本地优先同步至远端 (v{local_ver}, based on {remote_sha[:8]})"
                    )
                    await self._run_git(["commit", "-m", commit_msg], cwd=self.repo_dir)
                else:
                    await self._run_git(["checkout", "-B", "merge-candidate", "local-live"], cwd=self.repo_dir)
                    if behind_count == 0:
                        merge_mode = "local_push_only"
                        self._set_stage("merging", f"准备校验本地 {len(local_changed_files)} 个未推送改动并同步至 GitHub…")
                    else:
                        self._set_stage("merging", f"正在合并上游 {behind_count} 条提交到隔离暂存区…")
                        rc_m, out_m, err_m = await self._run_git(
                            ["merge", "--no-ff", "--no-commit", f"origin/{branch}"],
                            cwd=self.repo_dir,
                            check=False,
                        )
                        if rc_m == 0:
                            merge_mode = "clean_merge"
                        else:
                            if not (self.repo_dir / ".git" / "MERGE_HEAD").is_file():
                                raise SelfUpdateError("Git 合并失败，未修改运行目录：" + (err_m or out_m).strip()[:180])
                            if not can_ask_model:
                                _, u_out, _ = await self._run_git(
                                    ["diff", "--name-only", "--diff-filter=U"], cwd=self.repo_dir, check=False,
                                )
                                conflicts = [line.strip() for line in u_out.splitlines() if line.strip()]
                                if allow_upstream_align and conflicts:
                                    merge_mode = "upstream_align_merge"
                                    self._set_stage("merging", f"正在按已确认操作以远端为准对齐 {len(conflicts)} 个冲突文件…")
                                    for rel in conflicts:
                                        norm_rel = rel.replace("\\", "/")
                                        if is_protected_rel_path(norm_rel, allow_web_auth_update=False):
                                            await self._run_git(["checkout", "--ours", "--", rel], cwd=self.repo_dir, check=False)
                                            await self._run_git(["add", "--", rel], cwd=self.repo_dir, check=False)
                                            continue
                                        rc_t, _, _ = await self._run_git(["cat-file", "-e", f":3:{rel}"], cwd=self.repo_dir, check=False)
                                        if rc_t == 0:
                                            await self._run_git(["checkout", "--theirs", "--", rel], cwd=self.repo_dir)
                                            await self._run_git(["add", "--", rel], cwd=self.repo_dir)
                                        else:
                                            await self._run_git(["rm", "-f", "--", rel], cwd=self.repo_dir)
                                else:
                                    tb = build_update_troubleshoot(
                                        "本地修改与上游冲突",
                                        conflict_files=conflicts,
                                        same_version=(version_rel == "same"),
                                    )
                                    if conflicts:
                                        files_label = "、".join(conflicts[:6]) + (" 等" if len(conflicts) > 6 else "")
                                        raise SelfUpdateError(
                                            f"本地修改与上游冲突（{files_label}），请人工审查后重新同步，未修改运行目录",
                                            troubleshoot=tb,
                                        )
                                    raise SelfUpdateError(
                                        "本地修改与上游冲突，请人工审查后重新同步，未修改运行目录",
                                        troubleshoot=tb,
                                    )
                            else:
                                merge_mode = "ai_conflict_merge"
                                ai_resolved, used_model = await self._resolve_conflicts(
                                    commits=pending,
                                    allow_web_auth_update=settings.allow_web_auth_update,
                                )

                        # 检查是否有待提交变更并完成暂存区合并提交
                        _, st_after, _ = await self._run_git(["status", "--porcelain"], cwd=self.repo_dir)
                        if st_after.strip() or (self.repo_dir / ".git" / "MERGE_HEAD").is_file():
                            merged_ver_hint = _read_version_file(self.repo_dir)
                            commit_msg = (
                                f"chore(sync): 合并本地更新与远端提交 ({remote_sha[:8]}, v{merged_ver_hint})"
                                if ahead_count > 0
                                else f"chore(updater): merge origin/{branch} ({remote_sha[:8]})"
                            )
                            await self._run_git(
                                ["commit", "--no-edit", "-m", commit_msg],
                                cwd=self.repo_dir,
                            )

                await self._run_git(["merge-base", "--is-ancestor", remote_sha, "HEAD"], cwd=self.repo_dir)

                def candidate_snapshot() -> dict[str, str]:
                    return {rel: file_hash(src) for rel, src in _iter_managed_files(self.repo_dir).items()}

                candidate = await asyncio.to_thread(candidate_snapshot)
                staged_ver = _read_version_file(self.repo_dir)
                expected_ver = (
                    local_ver
                    if local_priority_sync
                    else (merge_version_texts(local_ver, remote_ver).strip() if local_newer_for_push else remote_ver)
                )
                if staged_ver != expected_ver:
                    raise SelfUpdateError(f"合并后版本（v{staged_ver}）与预期目标（v{expected_ver}）不一致")
                # 阶段 3：上线前四重校验门禁（不通过时自动触发模型精准自修最多 2 轮）
                self._set_stage("verifying", "正在运行语法、前端 DOM/CSP 与自动化单元测试门禁…")
                verify = await self._verify_staging(run_unit_tests=settings.run_unit_tests)
                repair_rounds = 0
                while not verify["ok"] and repair_rounds < MAX_REPAIR_ROUNDS and can_ask_model:
                    repair_rounds += 1
                    candidates = self._guess_broken_files(verify["error_summary"], ai_resolved)
                    if not candidates:
                        break
                    self._set_stage(
                        "repairing",
                        f"门禁检测到异常，正在调用模型执行第 {repair_rounds} 轮自动修复（{', '.join(candidates)}）…",
                    )
                    repaired_any = False
                    for rel in candidates:
                        fp = self.repo_dir / rel
                        if not fp.is_file():
                            continue
                        raw_txt = fp.read_text(encoding="utf-8", errors="replace")
                        if len(raw_txt) > MAX_FILE_LLM_CHARS:
                            continue
                        prompt = self._build_repair_prompt(
                            rel_path=rel,
                            file_content=raw_txt,
                            verify_error=verify["error_summary"],
                        )
                        fixed_raw, mdl = await self.llm_complete(prompt, "repair_verify")
                        if mdl:
                            used_model = mdl
                        fixed_txt = _extract_code_block(fixed_raw)
                        self._validate_resolved_file(rel, fixed_txt)
                        if not fixed_txt.endswith("\n"):
                            fixed_txt += "\n"
                        fp.write_text(fixed_txt, encoding="utf-8")
                        await self._run_git(["add", "--", rel], cwd=self.repo_dir)
                        if rel not in ai_resolved:
                            ai_resolved.append(rel)
                        repaired_any = True
                    if not repaired_any:
                        break
                    rc_staged, _, _ = await self._run_git(["diff", "--cached", "--quiet"], cwd=self.repo_dir, check=False)
                    if rc_staged != 0:
                        await self._run_git(
                            ["commit", "-m", f"fix(updater): AI auto-repair round {repair_rounds}"],
                            cwd=self.repo_dir,
                        )
                    candidate = await asyncio.to_thread(candidate_snapshot)
                    verify = await self._verify_staging(run_unit_tests=settings.run_unit_tests)

                if _read_version_file(self.app_root) != local_ver:
                    raise SelfUpdateError("验证期间部署版本已变化，请重新检查更新")
                if _read_version_file(self.repo_dir) != expected_ver:
                    raise SelfUpdateError("验证期间目标版本发生变化，请重新检查更新")
                self._state["last_verify_report"] = verify
                if not verify["ok"]:
                    err_txt = f"上线前门禁校验未通过，已拦截本次部署：\n{verify['error_summary'][:1000]}"
                    raise SelfUpdateError(
                        err_txt,
                        troubleshoot=build_update_troubleshoot(err_txt, verify_report=verify),
                    )

                # 生成人性化变更摘要
                if local_priority_sync:
                    summary_text = (
                        f"同版本（v{local_ver}）本地优先同步：将远端受管代码对齐为本地版本（{remote_diff_count} 个受管文件）"
                        if version_rel == "same"
                        else f"本地优先同步（v{local_ver}）：将远端受管代码对齐为本地版本（{remote_diff_count} 个受管文件）"
                    )
                    sum_model = ""
                elif can_ask_model:
                    summary_text, sum_model = await self._summarize_changes_with_llm(pending, ai_resolved)
                else:
                    summary_text = " · ".join(c["subject"] for c in pending[:3])[:240]
                    sum_model = ""
                if not used_model and sum_model:
                    used_model = sum_model
                new_ver = _read_version_file(self.repo_dir)

                self._state["last_merge_mode"] = merge_mode
                self._state["last_ai_resolved_files"] = ai_resolved
                self._state["last_ai_model"] = used_model
                self._state["last_run_summary"] = summary_text

                # 测试可能持续几分钟，期间开始的聊天不能被自动重启打断。
                deferred = scheduled and apply_deploy and self.chat_busy()
                if deferred:
                    apply_deploy = False

                if not apply_deploy:
                    if await asyncio.to_thread(candidate_snapshot) != candidate:
                        raise SelfUpdateError("校验过程中暂存代码发生变化，请重新验证")
                    if local_priority_sync:
                        await self._check_push_safety(branch)
                    # 半自动确认模式：暂存区 merge-candidate 已合并验收完毕，切回 local-live 等待确认部署
                    await self._run_git(["checkout", "local-live"], cwd=self.repo_dir, check=False)
                    self._state["running"] = False
                    self._state["ready_to_deploy"] = not local_priority_sync
                    self._set_stage(
                        "up_to_date" if local_priority_sync else "ready_to_deploy",
                        (f"同版本本地优先校验（v{new_ver}）已通过，尚未推送至远端" if local_priority_sync else
                         (f"v{new_ver} 已通过校验，聊天进行中，下次空闲巡检再部署" if deferred else
                          f"已预合并 v{new_ver} 并通过全部校验门禁，等待确认部署")),
                        status="local_ahead" if local_priority_sync else "ready_to_deploy",
                    )
                    self._append_history({
                        "ts": time.time(),
                        "trigger": trigger,
                        "action": "sync_remote_to_local_verify" if local_priority_sync else "stage_only",
                        "ok": True,
                        "from_version": _read_version_file(self.app_root),
                        "to_version": new_ver,
                        "remote_sha": remote_sha[:10],
                        "merge_mode": merge_mode,
                        "ai_resolved_files": ai_resolved,
                        "summary": summary_text,
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    })
                    self._save_state()
                    return {
                        "ok": True,
                        "updated": not local_priority_sync,
                        "deployed": False,
                        "pushed": False,
                        "ready_to_deploy": not local_priority_sync,
                        "to_version": new_ver,
                        "remote_sha": remote_sha[:10],
                        "merge_mode": merge_mode,
                        "ai_resolved_files": ai_resolved,
                        "summary": summary_text,
                        "verify": verify,
                    }

                # 阶段 4：推送安全检查 + 备份与原子同步 + 推送回 GitHub + 看门狗重启
                from_ver = _read_version_file(self.app_root)
                push_changed_files: list[str] = []
                if allow_push:
                    self._set_stage("verifying", "正在执行推送前隐私与受管文件边界校验…")
                    push_changed_files = await self._check_push_safety(branch)

                if local_priority_sync:
                    current_live = await asyncio.to_thread(
                        lambda: {rel: file_hash(src) for rel, src in _iter_managed_files(self.app_root).items()}
                    )
                    if current_live != live_snapshot:
                        raise SelfUpdateError("校验过程中本地代码发生变化，已中止推送，请重新检查并同步")
                    need_live_sync = False
                else:
                    need_live_sync = (behind_count > 0) or (candidate != live_snapshot)
                ready = await self._restart_ready(settings) if need_live_sync else False
                if need_live_sync and scheduled and not ready:
                    raise SelfUpdateError("独立恢复服务未就绪，已保留当前版本，可在控制台手动确认")

                backup_path: Path | None = None
                sync_stats = {"written": 0, "removed": 0}
                if need_live_sync:
                    self._set_stage("deploying", f"校验全部通过，正在备份 v{from_ver} 并热替换新版本 v{new_ver}…")
                    if ready:
                        _sync_file_atomic(Path(update_recovery.__file__), self.watchdog_path)
                    _, deleted, _ = await self._run_git(
                        ["diff", "--no-renames", "--diff-filter=D", "--name-only", "-z", pre_merge_sha, "HEAD"],
                        cwd=self.repo_dir,
                    )
                    backup_path = await asyncio.to_thread(self._create_live_backup, max_backups=settings.max_backups)
                    sync_stats = await asyncio.to_thread(
                        self._sync_staging_to_live, backup=backup_path, removed_paths=deleted.split("\0"),
                        expected_live=live_snapshot, expected_candidate=candidate,
                    )
                    deployed = True

                await self._run_git(["checkout", "-B", "local-live", "merge-candidate"], cwd=self.repo_dir)
                _, merged_head_sha, _ = await self._run_git(["rev-parse", "HEAD"], cwd=self.repo_dir)
                merged_head_sha = merged_head_sha.strip()

                pushed = False
                push_error = ""
                if allow_push and push_changed_files:
                    self._set_stage(
                        "pushing",
                        f"正在按本地优先将 {len(push_changed_files)} 个受管文件同步推送至 GitHub ({branch})…"
                        if local_priority_sync
                        else f"正在将合并后的 {len(push_changed_files)} 个改动文件推送到 GitHub ({branch})…",
                    )
                    rc_p, out_p, err_p = await self._run_git(
                        ["push", "origin", f"HEAD:refs/heads/{branch}"],
                        cwd=self.repo_dir,
                        token=settings.github_token,
                        timeout_sec=120.0,
                        check=False,
                    )
                    if rc_p == 0:
                        pushed = True
                        await self._run_git(["update-ref", f"refs/remotes/origin/{branch}", merged_head_sha], cwd=self.repo_dir, check=False)
                        self._state["last_remote_sha"] = merged_head_sha
                        self._state["last_applied_sha"] = merged_head_sha
                        self._state["remote_version"] = new_ver
                        self._state["ahead_count"] = 0
                        self._state["local_changed_files"] = []
                        self._state["remote_diff_files"] = []
                        self._state["remote_diff_count"] = 0
                        self._state["last_pushed_at"] = time.time()
                        self._state["last_pushed_sha"] = merged_head_sha
                    else:
                        push_error = _redact_token((err_p or out_p or f"exit={rc_p}").strip()[:280], settings.github_token)
                        if not deployed:
                            raise SelfUpdateError(
                                f"推送到 GitHub 失败：{push_error}",
                                troubleshoot=build_update_troubleshoot(f"git push 失败：{push_error}", conflict_files=push_changed_files),
                            )
                        self._state["last_applied_sha"] = remote_sha
                        self._state["last_error"] = f"本地已同步，但推送到 GitHub 失败：{push_error}"
                        self._state["last_troubleshoot"] = build_update_troubleshoot(
                            f"git push 失败：{push_error}", conflict_files=push_changed_files,
                        )
                else:
                    self._state["last_applied_sha"] = remote_sha
                    if behind_count > 0:
                        _, post_ahead, _ = await self._run_git(
                            ["rev-list", "--count", f"origin/{branch}..local-live"], cwd=self.repo_dir, check=False,
                        )
                        self._state["ahead_count"] = int((post_ahead or "0").strip() or "0")
                    post_diff = await self._diff_managed_files_vs_remote(branch)
                    self._state["remote_diff_files"] = post_diff[:20]
                    self._state["remote_diff_count"] = len(post_diff)

                self._state["local_version"] = new_ver
                self._state["behind_count"] = 0
                self._state["pending_commits"] = []
                self._state["ready_to_deploy"] = False
                if deployed:
                    self._state["last_deployed_at"] = time.time()

                restarting = False
                wd_mode = ""
                live_changed_any = bool(sync_stats["written"] or sync_stats["removed"])
                if deployed and live_changed_any:
                    if ready and backup_path is not None:
                        push_note = "并已推送至 GitHub，" if pushed else ""
                        self._set_stage(
                            "restarting",
                            f"已同步 {sync_stats['written']} 个文件，{push_note}正在通过看门狗重启并做健康自检…",
                            status="restarting",
                        )
                        ok_wd, wd_info = self._spawn_restart_watchdog(
                            backup_path=backup_path,
                            restart_command=settings.restart_command,
                        )
                        restarting = ok_wd
                        wd_mode = wd_info
                        if not ok_wd:
                            self._state["last_error"] = f"代码已同步，但拉起重启看门狗失败：{wd_info}"
                            self._state["status"] = "deployed_need_restart"
                    else:
                        push_note = "并已同步推送至 GitHub，" if pushed else ""
                        self._set_stage(
                            "deployed_need_restart",
                            f"已同步 v{new_ver}，{push_note}请手动重启服务以生效",
                            status="deployed_need_restart",
                        )
                elif pushed:
                    done_msg = (
                        f"已按同版本本地优先策略通过全部门禁校验，并将 {len(push_changed_files)} 个受管文件同步至 GitHub（{merged_head_sha[:8]}）"
                        if local_priority_sync
                        else f"本地 {len(push_changed_files)} 个改动已通过全部门禁校验并成功推送至 GitHub（{merged_head_sha[:8]}）"
                    )
                    self._set_stage("up_to_date", done_msg, status="up_to_date")
                else:
                    self._set_stage("deployed", f"已同步 v{new_ver}（无需重启）", status="deployed")

                self._append_history({
                    "ts": time.time(),
                    "trigger": trigger,
                    "action": "sync_remote_to_local" if local_priority_sync else ("merge_and_push" if allow_push else "deploy"),
                    "ok": not bool(push_error),
                    "from_version": from_ver,
                    "to_version": new_ver,
                    "remote_sha": (merged_head_sha if pushed else remote_sha)[:10],
                    "merge_mode": merge_mode,
                    "ai_resolved_files": ai_resolved,
                    "written_files": sync_stats["written"],
                    "removed_files": sync_stats["removed"],
                    "backup": backup_path.name if backup_path is not None else "",
                    "restarting": restarting,
                    "pushed": pushed,
                    "pushed_files": len(push_changed_files) if pushed else 0,
                    "error": push_error[:300] if push_error else "",
                    "summary": summary_text or (f"已将本地 {len(push_changed_files)} 个改动推送至 GitHub" if pushed else ""),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                })
                self._state["running"] = False
                self._save_state()
                return {
                    "ok": not bool(push_error),
                    "updated": bool(deployed or pushed),
                    "deployed": deployed,
                    "pushed": pushed,
                    "pushed_sha": merged_head_sha[:10] if pushed else "",
                    "pushed_files": push_changed_files if pushed else [],
                    "push_error": push_error,
                    "error": self._state.get("last_error", "") if push_error else "",
                    "from_version": from_ver,
                    "to_version": new_ver,
                    "remote_sha": (merged_head_sha if pushed else remote_sha)[:10],
                    "merge_mode": merge_mode,
                    "ai_resolved_files": ai_resolved,
                    "written_files": sync_stats["written"],
                    "removed_files": sync_stats["removed"],
                    "backup": backup_path.name if backup_path is not None else "",
                    "restarting": restarting,
                    "watchdog_mode": wd_mode,
                    "summary": summary_text,
                    "verify": verify,
                }
            except Exception as err:
                err_msg = _redact_token(str(err), settings.github_token)
                if deployed:
                    try:
                        await asyncio.to_thread(restore_backup, self.app_root, backup_path, self.manifest_path)
                        self._state.update(needs_reclone=True, skipped_sha=remote_sha, last_applied_sha="")
                    except Exception as recovery_err:
                        err_msg += f"；恢复失败，请人工检查：{recovery_err}"
                # 还原 staging 到 local-live 合并前状态，保持干净
                if (self.repo_dir / ".git").is_dir() and shutil.which("git"):
                    await self._run_git(["merge", "--abort"], cwd=self.repo_dir, check=False)
                    await self._run_git(["checkout", "local-live"], cwd=self.repo_dir, check=False)
                    if pre_merge_sha:
                        await self._run_git(["reset", "--hard", pre_merge_sha], cwd=self.repo_dir, check=False)
                self._state["running"] = False
                self._state["last_error"] = err_msg
                tb = getattr(err, "troubleshoot", None) or build_update_troubleshoot(
                    err_msg, verify_report=self._state.get("last_verify_report"),
                )
                self._state["last_troubleshoot"] = tb
                self._set_stage("failed", f"自动更新已中止：{err_msg[:220]}", status="error")
                self._append_history({
                    "ts": time.time(),
                    "trigger": trigger,
                    "action": "deploy" if apply_deploy else "stage_only",
                    "ok": False,
                    "error": err_msg[:400],
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                })
                self._save_state()
                return {"ok": False, "error": err_msg}

    async def close(self) -> None:
        task = self._bg_task
        if task and not task.done():
            # 不在文件替换和快照恢复中间取消写入。
            if self._state.get("stage") != "deploying":
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def start_background_update(
        self,
        settings: UpdateSettings,
        *,
        apply_deploy: bool = True,
        trigger: str = "webui",
        expected_sha: str = "",
        prefer_upstream_on_conflict: bool = False,
        conflict_strategy: str = "abort",
        push_to_github: bool = False,
        sync_remote_to_local: bool = False,
    ) -> dict[str, Any]:
        """异步拉起更新任务（供 WebUI 按钮即时返回，前端轮询状态展示实时阶段）。"""
        if self.get_snapshot(settings)["running"]:
            return {"ok": False, "already_running": True, "error": "已有更新任务正在执行，请稍候"}
        loop = asyncio.get_running_loop()
        self._bg_task = loop.create_task(
            self.run_update(
                settings,
                apply_deploy=apply_deploy,
                trigger=trigger,
                expected_sha=expected_sha,
                prefer_upstream_on_conflict=prefer_upstream_on_conflict,
                conflict_strategy=conflict_strategy,
                push_to_github=push_to_github,
                sync_remote_to_local=sync_remote_to_local,
            )
        )
        return {
            "ok": True,
            "started": True,
            "apply_deploy": apply_deploy,
            "push_to_github": bool(push_to_github or sync_remote_to_local),
            "sync_remote_to_local": bool(sync_remote_to_local),
        }

    async def rollback(
        self,
        settings: UpdateSettings,
        *,
        backup_name: str = "",
    ) -> dict[str, Any]:
        """从最近或指定的代码快照回滚生产目录并触发重启。"""
        if self.get_snapshot(settings)["running"]:
            return {"ok": False, "error": "当前正在执行更新任务，请稍后再试"}
        async with self._lock:
            backups = self.list_backups()
            if not backups:
                return {"ok": False, "error": "暂无可用的代码备份快照"}
            target_name = backup_name.strip() if backup_name else backups[0]["name"]
            clean_name = Path(target_name).name
            if clean_name != target_name or clean_name not in {b["name"] for b in backups}:
                return {"ok": False, "error": "非法的备份文件名"}
            backup_path = self.backups_dir / clean_name
            if not backup_path.is_file():
                return {"ok": False, "error": f"备份文件不存在：{clean_name}"}

            self._set_stage("rolling_back", f"正在从备份 {clean_name} 还原代码…", status="rolling_back")
            try:
                ready = await self._restart_ready(settings)
                if ready:
                    _sync_file_atomic(Path(update_recovery.__file__), self.watchdog_path)
                restored = await asyncio.to_thread(restore_backup, self.app_root, backup_path, self.manifest_path)
            except Exception as err:
                self._state["last_error"] = f"回滚失败：{err}"
                self._set_stage("failed", f"回滚失败：{err}", status="error")
                return {"ok": False, "error": str(err)}

            ver_after = _read_version_file(self.app_root)
            restarting = False
            self._state.update(needs_reclone=True, skipped_sha=self._state.get("last_applied_sha") or
                               self._state.get("last_remote_sha"), last_applied_sha="", ready_to_deploy=False,
                               last_remote_sha="", pending_commits=[], behind_count=0, last_checked_at=time.time(),
                               last_deployed_at=time.time(), last_verify_report={})
            if ready:
                restarting, _ = self._spawn_restart_watchdog(
                    backup_path=backup_path, restart_command=settings.restart_command, recovering=True,
                )
            self._state["local_version"] = ver_after
            self._state["last_error"] = ""
            self._state["last_troubleshoot"] = {}
            self._set_stage(
                "restarting" if restarting else "rolled_back",
                f"已还原备份 {clean_name}（v{ver_after}，共恢复 {restored} 个文件）" + ("，正在重启服务…" if restarting else "，请手动重启"),
                status="restarting" if restarting else "rolled_back",
            )
            self._append_history({
                "ts": time.time(),
                "trigger": "rollback",
                "action": "rollback",
                "ok": True,
                "to_version": ver_after,
                "backup": clean_name,
                "written_files": restored,
                "restarting": restarting,
                "summary": f"手动回滚至备份 {clean_name}（v{ver_after}）",
            })
            self._save_state()
            return {
                "ok": True,
                "backup": clean_name,
                "restored_files": restored,
                "to_version": ver_after,
                "restarting": restarting,
            }
