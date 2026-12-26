"""GitHub 开源仓库自动检查、三路合并、模型冲突融合、门禁测试与自愈热部署引擎。

设计原则：
1. 隔离工作区：所有 git 操作与测试均在 `runtime/updater/repo` 内进行，不要求生产目录有 `.git`，也绝不污染正在运行的服务。
2. 零额外模型进程：遇到代码冲突或门禁报错时，复用宿主已连接的 LLM 后端逐文件融合与自修，适配 952 MiB 轻量服务器。
3. 数据绝对保护：永不覆写 `runtime/`、`.venv/`、`.env`、`data/stickers/`、`data/persona_v2.md` 及（默认保护的）`web_auth.py`。
4. 自愈回滚：部署前自动快照备份（默认保留最近 2 份）；Linux systemd 下通过独立 transient unit 拉起看门狗重启并轮询健康检查，启动异常自动还原备份并拉起服务。
"""

from __future__ import annotations

import ast
import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import aiohttp

from . import __version__
from .integrations.plugins import is_newer_version, parse_version_tuple

logger = logging.getLogger(__name__)

DEFAULT_REPO_URL = "https://github.com/Zuo-yan/dafeiyu-lite"
DEFAULT_BRANCH = "main"
DEFAULT_RESTART_COMMAND = "sudo -n systemctl restart dafeiyu-lite.service"

MANAGED_TOP_ITEMS: tuple[str, ...] = (
    "VERSION",
    "README.md",
    "DEPLOY.md",
    "dafeiyu_lite",
    "extensions",
    "scripts",
    "tests",
    "docs",
    "deploy",
)

ALWAYS_PROTECTED_TOP: frozenset[str] = frozenset({
    "runtime",
    ".venv",
    "venv",
    ".git",
    ".env",
    "__pycache__",
})

ALWAYS_PROTECTED_PREFIXES: tuple[str, ...] = (
    "runtime/",
    ".venv/",
    "venv/",
    ".git/",
    "data/stickers/",
    "data/persona_v2.md",
    "data/persona.md",
)

WEB_AUTH_REL_PATH = "dafeiyu_lite/web_auth.py"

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


class SelfUpdateError(RuntimeError):
    """面向控制台与聊天可读展示的自更新异常。"""


def normalize_repo_url(raw_repo: str, *, allow_local: bool = False) -> tuple[str, str]:
    """标准化仓库地址，返回 `(git_url, github_slug)`。

    - 支持 `owner/repo` 简写（如 `Zuo-yan/dafeiyu-lite`）
    - 支持 `https://github.com/owner/repo[.git]` 及通用 HTTPS Git 仓库
    - 禁止内网/回环地址（SSRF 防护），单元测试时可通过 `allow_local=True` 放行本地路径/`file://`
    """
    raw = str(raw_repo or "").strip() or DEFAULT_REPO_URL
    if allow_local and (raw.startswith("file://") or Path(raw).exists()):
        return raw, ""

    if _REPO_SLUG_RE.fullmatch(raw):
        slug = raw[:-4] if raw.endswith(".git") else raw
        return f"https://github.com/{slug}.git", slug

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme != "https" or not host:
        raise SelfUpdateError("仓库地址格式无效：请填写 `owner/repo` 或 `https://...` Git 仓库地址")
    if parsed.username or parsed.password:
        raise SelfUpdateError("请勿在仓库地址中明文拼接账号或 Token，请使用「GitHub Token」密钥栏")

    if not allow_local:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            raise SelfUpdateError("出于安全限制，禁止绑定本地或内网仓库地址")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise SelfUpdateError("出于安全限制，禁止绑定内网或回环 IP 仓库地址")
        except ValueError:
            pass

    path = (parsed.path or "").strip("/")
    if not path:
        raise SelfUpdateError("仓库地址缺少仓库路径")
    clean_url = f"https://{host}" + (f":{parsed.port}" if parsed.port else "") + f"/{path}"
    if not clean_url.endswith(".git"):
        clean_url += ".git"

    slug = ""
    if host == "github.com":
        parts = path[:-4].split("/") if path.endswith(".git") else path.split("/")
        if len(parts) >= 2 and parts[0] and parts[1]:
            slug = f"{parts[0]}/{parts[1]}"
    return clean_url, slug


def normalize_branch(raw_branch: str) -> str:
    br = str(raw_branch or "").strip() or DEFAULT_BRANCH
    if not _BRANCH_RE.fullmatch(br) or ".." in br or br.startswith("/") or br.endswith("/") or br.startswith("-"):
        raise SelfUpdateError(f"非法的分支名称：{br}")
    return br


def is_protected_rel_path(rel_path: str, *, allow_web_auth_update: bool = False) -> bool:
    norm = str(rel_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/"):
        return True
    parts = norm.split("/")
    if any(p in ("", ".", "..", "__pycache__") for p in parts):
        return True
    if parts[0] in ALWAYS_PROTECTED_TOP or parts[0].startswith(".env"):
        return True
    for pref in ALWAYS_PROTECTED_PREFIXES:
        if norm == pref.rstrip("/") or norm.startswith(pref):
            return True
    if not allow_web_auth_update and norm == WEB_AUTH_REL_PATH:
        return True
    if norm.endswith((".pyc", ".pyo")):
        return True
    return False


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
        if not target.exists():
            continue
        if target.is_file():
            if not is_protected_rel_path(top, allow_web_auth_update=allow_web_auth_update):
                found[top] = target
        elif target.is_dir():
            for p in target.rglob("*"):
                if not p.is_file():
                    continue
                rel = p.relative_to(root).as_posix()
                if is_protected_rel_path(rel, allow_web_auth_update=allow_web_auth_update):
                    continue
                found[rel] = p
    return found


def _sync_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.upd-{secrets.token_hex(4)}"
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _build_watchdog_script() -> str:
    """生成脱离主进程 cgroup 运行的轻量重启与崩溃自动回滚看门狗脚本（纯标准库）。"""
    return '''#!/usr/bin/env python3
"""dafeiyu-lite 自更新重启与崩溃自动回滚看门狗（由 self_updater 自动生成）。"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path


def _update_state(state_path: Path, updates: dict) -> None:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    data.update(updates)
    data["updated_at"] = time.time()
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    os.replace(tmp, state_path)


def _poll_health(status_url: str, timeout_sec: float) -> tuple[bool, str]:
    deadline = time.time() + max(10.0, timeout_sec)
    last_err = "超时未就绪"
    while time.time() < deadline:
        try:
            req = urllib.request.Request(status_url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("version"):
                        return True, str(payload.get("version"))
        except Exception as err:
            last_err = f"{type(err).__name__}: {err}"
        time.sleep(2.0)
    return False, last_err


def _restore_backup(backup_path: Path, app_root: Path) -> None:
    if not backup_path.is_file():
        raise FileNotFoundError(f"备份文件不存在: {backup_path}")
    with tarfile.open(backup_path, "r:gz") as tf:
        for member in tf.getmembers():
            rel = member.name.replace("\\\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue
            if rel.startswith(("runtime/", ".venv/", "venv/", ".git/", "data/stickers/", ".env")):
                continue
            dst = (app_root / rel).resolve()
            try:
                dst.relative_to(app_root.resolve())
            except ValueError:
                continue
            if member.isdir():
                dst.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dst.parent.mkdir(parents=True, exist_ok=True)
                src_f = tf.extractfile(member)
                if src_f is not None:
                    tmp = dst.parent / f".{dst.name}.rbk"
                    tmp.write_bytes(src_f.read())
                    os.replace(tmp, dst)


def _run_restart(cmd_str: str) -> tuple[bool, str]:
    cmd = shlex.split(cmd_str)
    if not cmd:
        return False, "重启命令为空"
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip()
    return False, ((proc.stderr or proc.stdout or "").strip() or f"exit={proc.returncode}")


def main() -> int:
    if len(sys.argv) < 6:
        return 2
    app_root = Path(sys.argv[1]).resolve()
    state_path = Path(sys.argv[2]).resolve()
    backup_path = Path(sys.argv[3]).resolve()
    status_url = sys.argv[4]
    restart_cmd = sys.argv[5]
    timeout_sec = float(sys.argv[6]) if len(sys.argv) > 6 else 65.0

    # 预留 1.5 秒让 WebUI/QQ 返回触发成功响应
    time.sleep(1.5)
    ok_cmd, msg_cmd = _run_restart(restart_cmd)
    if not ok_cmd:
        _update_state(state_path, {
            "status": "restart_failed",
            "last_error": f"执行重启命令失败：{msg_cmd[:300]}",
            "running": False,
        })
        return 1

    healthy, info = _poll_health(status_url, timeout_sec)
    if healthy:
        _update_state(state_path, {
            "status": "deployed",
            "local_version": info,
            "last_error": "",
            "last_deployed_at": time.time(),
            "running": False,
            "stage": "done",
            "stage_message": f"新版本 v{info} 已重启并通过健康检查",
        })
        return 0

    # 健康检查未通过：自动还原备份并重新拉起旧版本
    try:
        _restore_backup(backup_path, app_root)
        _run_restart(restart_cmd)
        rb_ok, rb_ver = _poll_health(status_url, 45.0)
        _update_state(state_path, {
            "status": "rolled_back",
            "last_error": f"新版本启动健康检查失败（{info[:180]}），已自动回滚至备份（恢复状态：{'成功 v' + rb_ver if rb_ok else '请人工检查'}）",
            "running": False,
            "stage": "rolled_back",
            "stage_message": "新版本启动异常，已触发自动回滚",
        })
    except Exception as rb_err:
        _update_state(state_path, {
            "status": "rollback_failed",
            "last_error": f"新版本启动失败且自动回滚异常：{rb_err}",
            "running": False,
            "stage": "failed",
        })
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
'''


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
    github_token: str = ""

    @classmethod
    def from_plugin(cls, cfg: dict[str, Any] | None, secrets_map: dict[str, str] | None = None) -> "UpdateSettings":
        c = cfg if isinstance(cfg, dict) else {}
        s = secrets_map if isinstance(secrets_map, dict) else {}
        mode = str(c.get("sync_mode") or "auto").strip().lower()
        if mode not in ("auto", "confirm", "manual"):
            mode = "auto"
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
        )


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
        self._state: dict[str, Any] = self._load_state()

    def _default_state(self) -> dict[str, Any]:
        return {
            "status": "idle",
            "running": False,
            "stage": "idle",
            "stage_message": "尚未检查更新",
            "repo_url": DEFAULT_REPO_URL,
            "repo_slug": "Zuo-yan/dafeiyu-lite",
            "branch": DEFAULT_BRANCH,
            "local_version": _read_version_file(self.app_root),
            "remote_version": "",
            "last_checked_at": 0.0,
            "last_deployed_at": 0.0,
            "last_applied_sha": "",
            "last_remote_sha": "",
            "behind_count": 0,
            "pending_commits": [],
            "ready_to_deploy": False,
            "last_merge_mode": "",
            "last_ai_resolved_files": [],
            "last_ai_model": "",
            "last_run_summary": "",
            "last_verify_report": {},
            "last_error": "",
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
                st = p.stat()
                items.append({
                    "name": p.name,
                    "size_kb": round(st.st_size / 1024.0, 1),
                    "created_at": st.st_mtime,
                })
            except OSError:
                continue
        return items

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
        snap["running"] = bool(self._lock.locked() or (self._bg_task is not None and not self._bg_task.done()))
        snap["local_version"] = _read_version_file(self.app_root)
        snap["git_available"] = bool(shutil.which("git"))
        snap["node_available"] = bool(shutil.which("node"))
        snap["backups"] = self.list_backups()
        if settings is not None:
            try:
                git_url, slug = normalize_repo_url(settings.repo_url, allow_local=self.allow_local_repos)
                snap["configured_repo_url"] = git_url
                snap["configured_repo_slug"] = slug
            except SelfUpdateError:
                snap["configured_repo_url"] = settings.repo_url
                snap["configured_repo_slug"] = ""
            snap["configured_branch"] = settings.branch
            snap["sync_mode"] = settings.sync_mode
            snap["check_interval_hours"] = settings.check_interval_hours
            snap["auto_restart"] = settings.auto_restart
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
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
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
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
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
        cmd = [git_bin]
        if token:
            basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            cmd.extend(["-c", f"http.extraheader=AUTHORIZATION: basic {basic}"])
        cmd.extend(git_args)
        rc, out, err = await self._run_cmd(cmd, cwd=cwd, timeout_sec=timeout_sec, token=token)
        if check and rc != 0:
            detail = (err.strip() or out.strip() or f"exit={rc}")[:400]
            raise SelfUpdateError(f"git {' '.join(git_args[:2])} 失败：{detail}")
        return rc, out, err

    async def _sync_live_into_staging_branch(self, *, allow_web_auth_update: bool) -> bool:
        """将当前生产目录受管文件快照进 staging 的 local-live 分支，返回是否产生了新的本地差异提交。"""
        live_files = _iter_managed_files(self.app_root, allow_web_auth_update=allow_web_auth_update)
        staging_files = _iter_managed_files(self.repo_dir, allow_web_auth_update=allow_web_auth_update)

        # 删除 live 中不存在但 staging 中存在的受管文件（仅针对本机确实删除过的文件）
        for rel, st_path in staging_files.items():
            if rel not in live_files:
                try:
                    st_path.unlink()
                except OSError:
                    pass

        # 写入/覆盖所有 live 受管文件
        for rel, live_path in live_files.items():
            dst = self.repo_dir / rel
            if dst.is_file():
                try:
                    if dst.read_bytes() == live_path.read_bytes():
                        continue
                except OSError:
                    pass
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(live_path, dst)

        _rc, status_out, _err = await self._run_git(["status", "--porcelain"], cwd=self.repo_dir)
        if not status_out.strip():
            return False
        await self._run_git(["add", "-A"], cwd=self.repo_dir)
        await self._run_git(
            ["commit", "-m", f"chore(updater): snapshot live instance v{_read_version_file(self.app_root)}"],
            cwd=self.repo_dir,
        )
        return True

    async def _find_best_ancestor_commit(self, branch: str, local_ver: str) -> str:
        """在上游提交历史中寻找最匹配当前线上 VERSION 的共同祖先提交，避免无谓冲突。"""
        _rc, rev_out, _err = await self._run_git(
            ["rev-list", "-n", "60", f"origin/{branch}"],
            cwd=self.repo_dir,
        )
        commits = [line.strip() for line in rev_out.splitlines() if line.strip()]
        if not commits:
            raise SelfUpdateError(f"上游分支 origin/{branch} 没有任何提交")

        matched: list[str] = []
        for sha in commits:
            rc_v, v_out, _ = await self._run_git(["show", f"{sha}:VERSION"], cwd=self.repo_dir, check=False)
            if rc_v == 0 and v_out.strip() == local_ver:
                matched.append(sha)
                if len(matched) >= 3:
                    break
        if matched:
            return matched[0]
        # 未找到精确同版本提交时，回退取最新 commit 作为基线（若版本低于上游则取最旧可用提交以保留新功能差量）
        rc_head_v, head_v, _ = await self._run_git(["show", f"{commits[0]}:VERSION"], cwd=self.repo_dir, check=False)
        if rc_head_v == 0 and head_v.strip() and is_newer_version(head_v.strip(), local_ver):
            return commits[-1]
        return commits[0]

    async def _ensure_staging_repo(self, settings: UpdateSettings) -> tuple[str, str, str]:
        """初始化或刷新隔离暂存 Git 仓库，返回 `(git_url, slug, branch)`。"""
        git_url, slug = normalize_repo_url(settings.repo_url, allow_local=self.allow_local_repos)
        branch = normalize_branch(settings.branch)
        self.updater_dir.mkdir(parents=True, exist_ok=True)

        need_reclone = not (self.repo_dir / ".git").is_dir()
        if not need_reclone:
            rc_r, cur_url, _ = await self._run_git(
                ["remote", "get-url", "origin"], cwd=self.repo_dir, check=False
            )
            if rc_r != 0 or cur_url.strip() != git_url:
                need_reclone = True

        if need_reclone:
            if self.repo_dir.exists():
                shutil.rmtree(self.repo_dir, ignore_errors=True)
            await self._run_git(
                ["clone", "--no-tags", "--depth", "60", "--branch", branch, git_url, str(self.repo_dir)],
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
            had_local_edits = await self._sync_live_into_staging_branch(
                allow_web_auth_update=settings.allow_web_auth_update
            )
            if not had_local_edits:
                self._state["last_applied_sha"] = base_sha
        else:
            # 清理可能残留的半合并状态
            await self._run_git(["merge", "--abort"], cwd=self.repo_dir, check=False)
            await self._run_git(["checkout", "-B", "local-live", "local-live"], cwd=self.repo_dir, check=False)
            await self._run_git(["reset", "--hard", "HEAD"], cwd=self.repo_dir, check=False)
            await self._run_git(
                ["fetch", "--no-tags", "--depth", "60", "origin", branch],
                cwd=self.repo_dir,
                token=settings.github_token,
                timeout_sec=90.0,
            )
            # 确保 origin/<branch> 指向 FETCH_HEAD
            await self._run_git(["update-ref", f"refs/remotes/origin/{branch}", "FETCH_HEAD"], cwd=self.repo_dir)

        self._state["repo_url"] = git_url
        self._state["repo_slug"] = slug
        self._state["branch"] = branch
        return git_url, slug, branch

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

                self._state["last_checked_at"] = time.time()
                self._state["last_remote_sha"] = remote_sha
                self._state["remote_version"] = remote_ver
                self._state["local_version"] = _read_version_file(self.app_root)
                self._state["behind_count"] = behind_count
                self._state["pending_commits"] = pending
                self._state["last_error"] = ""
                if behind_count > 0:
                    self._state["status"] = "update_available"
                    self._state["stage"] = "update_available"
                    ver_part = f"（v{remote_ver}）" if remote_ver else ""
                    self._state["stage_message"] = f"检测到 {behind_count} 条上游新提交{ver_part}"
                else:
                    self._state["status"] = "up_to_date"
                    self._state["stage"] = "up_to_date"
                    self._state["stage_message"] = "当前已是仓库最新版本"
                    self._state["ready_to_deploy"] = False
                self._save_state()
                return {
                    "ok": True,
                    "has_update": behind_count > 0,
                    "behind_count": behind_count,
                    "local_version": self._state["local_version"],
                    "remote_version": remote_ver,
                    "remote_sha": remote_sha[:10],
                    "repo_url": git_url,
                    "repo_slug": slug,
                    "branch": branch,
                    "pending_commits": pending,
                }
            except Exception as err:
                err_msg = _redact_token(str(err), settings.github_token)
                self._state["last_checked_at"] = time.time()
                self._state["last_error"] = err_msg
                self._state["status"] = "error"
                self._state["stage"] = "error"
                self._state["stage_message"] = f"检查更新失败：{err_msg[:180]}"
                self._save_state()
                return {"ok": False, "error": err_msg, "has_update": False}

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

    async def _verify_staging(self, *, run_unit_tests: bool) -> dict[str, Any]:
        """上线前四重校验门禁：Python 字节码、前端 DOM/CSP/Changelog、Node JS 语法、核心单元测试。"""
        checks: list[dict[str, Any]] = []
        error_lines: list[str] = []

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
                    new_cnt = len(cl_new.get("releases") or [])
                    live_cl = self.app_root / "dafeiyu_lite" / "web_assets" / "changelog.json"
                    if live_cl.is_file():
                        old_cnt = len((json.loads(live_cl.read_text(encoding="utf-8"))).get("releases") or [])
                        if new_cnt < old_cnt:
                            raise ValueError(f"changelog.json 历史记录丢失（{old_cnt} -> {new_cnt}）")
                checks.append({"name": "frontend_static", "ok": True, "detail": f"DOM/CSP 静态校验通过（{len(all_ids)} IDs）"})
            except Exception as err:
                checks.append({"name": "frontend_static", "ok": False, "detail": str(err)})
                error_lines.append(f"[frontend_static] {err}")

        # 3. Node JS 语法校验（若系统已安装 node）
        node_bin = shutil.which("node")
        if node_bin and web_dir.is_dir():
            js_files = [
                web_dir / fn
                for fn in ("app.js", "navigation.js", "pet.js", "login.js")
                if (web_dir / fn).is_file()
            ]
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
        if run_unit_tests and (self.repo_dir / "tests").is_dir():
            if self.unit_test_args is not None:
                cmd = [sys.executable, *self.unit_test_args]
            else:
                cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
            rc, out, err = await self._run_cmd(
                cmd,
                cwd=self.repo_dir,
                timeout_sec=120.0,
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

        all_ok = all(c["ok"] for c in checks)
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
        backup_path = self.backups_dir / f"backup-{ts}-v{ver}.tar.gz"
        live_files = _iter_managed_files(self.app_root, allow_web_auth_update=allow_web_auth_update)
        tmp = backup_path.with_suffix(".tmp")
        try:
            with tarfile.open(tmp, "w:gz") as tf:
                for rel, abs_p in sorted(live_files.items()):
                    tf.add(abs_p, arcname=rel)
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

    def _sync_staging_to_live(self, *, allow_web_auth_update: bool = False) -> dict[str, int]:
        staging_files = _iter_managed_files(self.repo_dir, allow_web_auth_update=allow_web_auth_update)
        old_managed: set[str] = set()
        if self.manifest_path.is_file():
            try:
                raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    old_managed = {str(x) for x in raw}
            except (OSError, json.JSONDecodeError):
                pass

        written = 0
        removed = 0
        for rel, src_path in staging_files.items():
            if is_protected_rel_path(rel, allow_web_auth_update=allow_web_auth_update):
                continue
            dst = self.app_root / rel
            if dst.is_file():
                try:
                    if dst.read_bytes() == src_path.read_bytes():
                        continue
                except OSError:
                    pass
            _sync_file_atomic(src_path, dst)
            written += 1

        # 仅清理先前在受管清单里、但上游合并后已移除的文件（绝不碰非受管用户文件）
        for old_rel in old_managed:
            if old_rel not in staging_files and not is_protected_rel_path(
                old_rel, allow_web_auth_update=allow_web_auth_update
            ):
                target = self.app_root / old_rel
                if target.is_file():
                    try:
                        target.unlink()
                        removed += 1
                    except OSError:
                        pass

        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(
            json.dumps(sorted(staging_files.keys()), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return {"written": written, "removed": removed}

    def _spawn_restart_watchdog(self, *, backup_path: Path, restart_command: str) -> tuple[bool, str]:
        self.watchdog_path.parent.mkdir(parents=True, exist_ok=True)
        self.watchdog_path.write_text(_build_watchdog_script(), encoding="utf-8")
        try:
            os.chmod(self.watchdog_path, 0o755)
        except OSError:
            pass

        status_url = f"http://{self.webui_host}:{self.webui_port}/api/status"
        wd_args = [
            sys.executable,
            str(self.watchdog_path),
            str(self.app_root),
            str(self.state_path),
            str(backup_path),
            status_url,
            restart_command,
            "65",
        ]
        log_path = self.updater_dir / "watchdog.log"

        # Linux systemd 环境优先通过独立 transient unit 拉起看门狗，防止被主服务重启连带 SIGKILL
        if sys.platform.startswith("linux") and shutil.which("systemd-run") and shutil.which("sudo"):
            unit_name = f"dafeiyu-updater-watchdog-{secrets.token_hex(4)}"
            sd_cmd = [
                "sudo",
                "-n",
                "systemd-run",
                f"--unit={unit_name}",
                "--description=Dafeiyu Self-Updater Health Watchdog",
                "--collect",
                *wd_args,
            ]
            try:
                proc = subprocess.run(sd_cmd, capture_output=True, text=True, timeout=15)
                if proc.returncode == 0:
                    return True, f"systemd transient unit ({unit_name})"
                logger.warning("systemd-run 拉起看门狗未成功，回退独立子进程: %s", (proc.stderr or "").strip()[:200])
            except Exception as err:
                logger.warning("systemd-run 调用异常，回退独立子进程: %s", err)

        try:
            with log_path.open("ab") as log_f:
                subprocess.Popen(
                    wd_args,
                    cwd=str(self.updater_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=log_f,
                    stderr=log_f,
                    start_new_session=True,
                )
            return True, "detached-subprocess"
        except Exception as err:
            return False, str(err)

    async def run_update(
        self,
        settings: UpdateSettings,
        *,
        apply_deploy: bool = True,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        """执行完整更新流水线：检查 -> 三路合并 -> 模型解冲突 -> 门禁校验与自修 -> 备份部署与看门狗重启。"""
        if self._lock.locked():
            return {"ok": False, "error": "已有更新任务正在执行，请稍候查看进度"}

        t0 = time.perf_counter()
        async with self._lock:
            self._state["running"] = True
            self._state["last_error"] = ""
            self._set_stage("checking", "正在连接 GitHub 仓库拉取最新代码…", status="running")

            pre_merge_sha = ""
            try:
                git_url, slug, branch = await self._ensure_staging_repo(settings)
                await self._sync_live_into_staging_branch(
                    allow_web_auth_update=settings.allow_web_auth_update
                )
                _, pre_merge_sha, _ = await self._run_git(["rev-parse", "HEAD"], cwd=self.repo_dir)
                pre_merge_sha = pre_merge_sha.strip()
                _, remote_sha, _ = await self._run_git(["rev-parse", f"origin/{branch}"], cwd=self.repo_dir)
                remote_sha = remote_sha.strip()
                rc_rv, rv_out, _ = await self._run_git(["show", f"origin/{branch}:VERSION"], cwd=self.repo_dir, check=False)
                remote_ver = rv_out.strip() if rc_rv == 0 else ""

                pending = await self._list_pending_commits(branch, limit=15)
                _, cnt_out, _ = await self._run_git(
                    ["rev-list", "--count", f"local-live..origin/{branch}"], cwd=self.repo_dir
                )
                behind_count = int((cnt_out or "0").strip() or "0")

                self._state["last_checked_at"] = time.time()
                self._state["last_remote_sha"] = remote_sha
                self._state["remote_version"] = remote_ver
                self._state["behind_count"] = behind_count
                self._state["pending_commits"] = pending

                if behind_count == 0:
                    self._state["running"] = False
                    self._state["ready_to_deploy"] = False
                    self._set_stage("up_to_date", "当前代码已是仓库最新版本，无需合并", status="up_to_date")
                    return {
                        "ok": True,
                        "updated": False,
                        "deployed": False,
                        "message": "当前已是最新版本，无需更新",
                        "local_version": _read_version_file(self.app_root),
                    }

                # 阶段 2：在隔离分支 merge-candidate 执行三路合并 + 模型冲突融合（保持 local-live 纯净）
                await self._run_git(["checkout", "-B", "merge-candidate", "local-live"], cwd=self.repo_dir)
                self._set_stage("merging", f"正在合并上游 {behind_count} 条提交到隔离暂存区…")
                rc_m, out_m, err_m = await self._run_git(
                    ["merge", "--no-ff", "--no-commit", f"origin/{branch}"],
                    cwd=self.repo_dir,
                    check=False,
                )
                ai_resolved: list[str] = []
                used_model = ""
                if rc_m == 0:
                    merge_mode = "clean_merge"
                else:
                    merge_mode = "ai_conflict_merge"
                    ai_resolved, used_model = await self._resolve_conflicts(
                        commits=pending,
                        allow_web_auth_update=settings.allow_web_auth_update,
                    )

                # 检查是否有待提交变更并完成暂存区合并提交
                _, st_after, _ = await self._run_git(["status", "--porcelain"], cwd=self.repo_dir)
                if st_after.strip() or (self.repo_dir / ".git" / "MERGE_HEAD").is_file():
                    await self._run_git(
                        ["commit", "--no-edit", "-m", f"chore(updater): merge origin/{branch} ({remote_sha[:8]})"],
                        cwd=self.repo_dir,
                    )

                # 阶段 3：上线前四重校验门禁（不通过时自动触发模型精准自修最多 2 轮）
                self._set_stage("verifying", "正在运行语法、前端 DOM/CSP 与自动化单元测试门禁…")
                verify = await self._verify_staging(run_unit_tests=settings.run_unit_tests)
                repair_rounds = 0
                while not verify["ok"] and repair_rounds < MAX_REPAIR_ROUNDS and self.llm_complete is not None:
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
                    verify = await self._verify_staging(run_unit_tests=settings.run_unit_tests)

                if not verify["ok"]:
                    raise SelfUpdateError(f"上线前门禁校验未通过，已拦截本次部署：\n{verify['error_summary'][:1000]}")

                # 生成人性化变更摘要
                summary_text, sum_model = await self._summarize_changes_with_llm(pending, ai_resolved)
                if not used_model and sum_model:
                    used_model = sum_model
                new_ver = _read_version_file(self.repo_dir)

                self._state["last_merge_mode"] = merge_mode
                self._state["last_ai_resolved_files"] = ai_resolved
                self._state["last_ai_model"] = used_model
                self._state["last_run_summary"] = summary_text
                self._state["last_verify_report"] = verify

                if not apply_deploy:
                    # 半自动确认模式：暂存区 merge-candidate 已合并验收完毕，切回 local-live 等待确认部署
                    await self._run_git(["checkout", "local-live"], cwd=self.repo_dir, check=False)
                    self._state["running"] = False
                    self._state["ready_to_deploy"] = True
                    self._set_stage(
                        "ready_to_deploy",
                        f"已预合并 v{new_ver} 并通过全部校验门禁，等待确认部署",
                        status="ready_to_deploy",
                    )
                    self._append_history({
                        "ts": time.time(),
                        "trigger": trigger,
                        "action": "stage_only",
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
                        "updated": True,
                        "deployed": False,
                        "ready_to_deploy": True,
                        "to_version": new_ver,
                        "remote_sha": remote_sha[:10],
                        "merge_mode": merge_mode,
                        "ai_resolved_files": ai_resolved,
                        "summary": summary_text,
                        "verify": verify,
                    }

                # 阶段 4：备份 + 原子同步到生产目录 + 推进 local-live + 看门狗重启
                from_ver = _read_version_file(self.app_root)
                self._set_stage("deploying", f"校验全部通过，正在备份 v{from_ver} 并热替换新版本 v{new_ver}…")
                backup_path = self._create_live_backup(
                    max_backups=settings.max_backups,
                    allow_web_auth_update=settings.allow_web_auth_update,
                )
                sync_stats = self._sync_staging_to_live(allow_web_auth_update=settings.allow_web_auth_update)
                await self._run_git(["checkout", "-B", "local-live", "merge-candidate"], cwd=self.repo_dir, check=False)

                self._state["last_applied_sha"] = remote_sha
                self._state["local_version"] = new_ver
                self._state["behind_count"] = 0
                self._state["pending_commits"] = []
                self._state["ready_to_deploy"] = False
                self._state["last_deployed_at"] = time.time()

                restarting = False
                wd_mode = ""
                if settings.auto_restart and settings.restart_command:
                    self._set_stage("restarting", f"已同步 {sync_stats['written']} 个文件，正在通过看门狗重启并做健康自检…", status="restarting")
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
                    self._set_stage("deployed", f"已同步 v{new_ver}（共更新 {sync_stats['written']} 个文件，未开启自动重启）", status="deployed")

                self._append_history({
                    "ts": time.time(),
                    "trigger": trigger,
                    "action": "deploy",
                    "ok": True,
                    "from_version": from_ver,
                    "to_version": new_ver,
                    "remote_sha": remote_sha[:10],
                    "merge_mode": merge_mode,
                    "ai_resolved_files": ai_resolved,
                    "written_files": sync_stats["written"],
                    "removed_files": sync_stats["removed"],
                    "backup": backup_path.name,
                    "restarting": restarting,
                    "summary": summary_text,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                })
                self._state["running"] = False
                self._save_state()
                return {
                    "ok": True,
                    "updated": True,
                    "deployed": True,
                    "from_version": from_ver,
                    "to_version": new_ver,
                    "remote_sha": remote_sha[:10],
                    "merge_mode": merge_mode,
                    "ai_resolved_files": ai_resolved,
                    "written_files": sync_stats["written"],
                    "removed_files": sync_stats["removed"],
                    "backup": backup_path.name,
                    "restarting": restarting,
                    "watchdog_mode": wd_mode,
                    "summary": summary_text,
                    "verify": verify,
                }
            except Exception as err:
                err_msg = _redact_token(str(err), settings.github_token)
                # 还原 staging 到 local-live 合并前状态，保持干净
                if (self.repo_dir / ".git").is_dir():
                    await self._run_git(["merge", "--abort"], cwd=self.repo_dir, check=False)
                    await self._run_git(["checkout", "local-live"], cwd=self.repo_dir, check=False)
                    if pre_merge_sha:
                        await self._run_git(["reset", "--hard", pre_merge_sha], cwd=self.repo_dir, check=False)
                self._state["running"] = False
                self._state["last_error"] = err_msg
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

    def start_background_update(
        self,
        settings: UpdateSettings,
        *,
        apply_deploy: bool = True,
        trigger: str = "webui",
    ) -> dict[str, Any]:
        """异步拉起更新任务（供 WebUI 按钮即时返回，前端轮询状态展示实时阶段）。"""
        if self._lock.locked() or (self._bg_task is not None and not self._bg_task.done()):
            return {"ok": False, "already_running": True, "error": "已有更新任务正在执行，请稍候"}
        loop = asyncio.get_running_loop()
        self._bg_task = loop.create_task(
            self.run_update(settings, apply_deploy=apply_deploy, trigger=trigger)
        )
        return {"ok": True, "started": True, "apply_deploy": apply_deploy}

    async def rollback(
        self,
        settings: UpdateSettings,
        *,
        backup_name: str = "",
    ) -> dict[str, Any]:
        """从最近或指定的代码快照回滚生产目录并触发重启。"""
        if self._lock.locked():
            return {"ok": False, "error": "当前正在执行更新任务，请稍后再试"}
        async with self._lock:
            backups = self.list_backups()
            if not backups:
                return {"ok": False, "error": "暂无可用的代码备份快照"}
            target_name = backup_name.strip() if backup_name else backups[0]["name"]
            clean_name = Path(target_name).name
            if clean_name != target_name or not clean_name.endswith(".tar.gz"):
                return {"ok": False, "error": "非法的备份文件名"}
            backup_path = self.backups_dir / clean_name
            if not backup_path.is_file():
                return {"ok": False, "error": f"备份文件不存在：{clean_name}"}

            self._set_stage("rolling_back", f"正在从备份 {clean_name} 还原代码…", status="rolling_back")
            restored = 0
            try:
                with tarfile.open(backup_path, "r:gz") as tf:
                    for member in tf.getmembers():
                        rel = member.name.replace("\\", "/")
                        while rel.startswith("./"):
                            rel = rel[2:]
                        if not rel or rel.startswith("/") or ".." in rel.split("/"):
                            continue
                        if is_protected_rel_path(rel, allow_web_auth_update=settings.allow_web_auth_update):
                            continue
                        dst = (self.app_root / rel).resolve()
                        try:
                            dst.relative_to(self.app_root.resolve())
                        except ValueError:
                            continue
                        if member.isdir():
                            dst.mkdir(parents=True, exist_ok=True)
                        elif member.isfile():
                            src_f = tf.extractfile(member)
                            if src_f is not None:
                                dst.parent.mkdir(parents=True, exist_ok=True)
                                tmp = dst.parent / f".{dst.name}.rbk-{secrets.token_hex(3)}"
                                tmp.write_bytes(src_f.read())
                                os.replace(tmp, dst)
                                restored += 1
            except Exception as err:
                self._state["last_error"] = f"回滚失败：{err}"
                self._set_stage("failed", f"回滚失败：{err}", status="error")
                return {"ok": False, "error": str(err)}

            ver_after = _read_version_file(self.app_root)
            restarting = False
            if settings.auto_restart and settings.restart_command:
                ok_wd, _ = self._spawn_restart_watchdog(
                    backup_path=backup_path,
                    restart_command=settings.restart_command,
                )
                restarting = ok_wd

            self._state["local_version"] = ver_after
            self._state["last_error"] = ""
            self._set_stage(
                "rolled_back",
                f"已还原备份 {clean_name}（v{ver_after}，共恢复 {restored} 个文件）" + ("，正在重启服务…" if restarting else ""),
                status="rolled_back",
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
