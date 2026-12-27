"""精确代码补丁解析、唯一性校验与应用器（支持结构化 JSON 与 SEARCH/REPLACE 块）。"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from pathlib import Path
from typing import Mapping

from .guardrails import normalize_rel_path
from .models import PatchEdit, PatchProposal

_SEARCH_REPLACE_RE = re.compile(
    r"FILE:\s*(?P<path>[^\r\n]+)\r?\n"
    r"<<<<<<<\s*SEARCH\r?\n(?P<search>.*?)\r?\n=======\r?\n(?P<replace>.*?)\r?\n>>>>>>>\s*REPLACE",
    flags=re.DOTALL,
)


class PatchApplicationError(ValueError):
    """补丁格式错误、上下文无法唯一匹配或目标文件不存在时抛出。"""


def _extract_json_payload(raw_text: str) -> dict | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    # 支持 ```json ... ``` 围栏或裸 JSON 对象
    fenced = re.search(r"```(?:json)?\s*\r?\n(\{.*?\})\r?\n```", text, flags=re.DOTALL)
    candidate = fenced.group(1).strip() if fenced else text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end <= start:
            return None
        candidate = candidate[start : end + 1]
    try:
        obj = json.loads(candidate)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def parse_patch_proposal(
    raw_text: str,
    *,
    model_id: str = "",
    latency_ms: float = 0.0,
) -> PatchProposal:
    """从模型原始输出解析出结构化 `PatchProposal`。

    优先级：
    1. 结构化 JSON（`{"hypothesis": ..., "rationale": ..., "edits": [{"path", "search", "replace"}]}`）
    2. `FILE: <rel_path>` + `<<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE` 块
    """
    text = (raw_text or "").strip()
    if not text:
        raise PatchApplicationError("模型返回空输出，无法解析代码补丁")

    # 1. 尝试结构化 JSON
    payload = _extract_json_payload(text)
    if payload is not None and isinstance(payload.get("edits"), list):
        edits: list[PatchEdit] = []
        for idx, item in enumerate(payload["edits"]):
            if not isinstance(item, dict):
                raise PatchApplicationError(f"edits[{idx}] 必须是对象")
            rel = normalize_rel_path(str(item.get("path") or item.get("rel_path") or ""))
            if not rel:
                raise PatchApplicationError(f"edits[{idx}] 缺少目标文件路径 path")
            mode = str(item.get("mode") or "search_replace").strip().lower()
            if mode not in ("search_replace", "full_file"):
                raise PatchApplicationError(f"edits[{idx}] 不支持的编辑模式: {mode}")
            search = str(item.get("search") or "")
            replace = str(item.get("replace") or "")
            if mode == "search_replace" and not search:
                raise PatchApplicationError(f"edits[{idx}] ({rel}) 的 search 内容为空")
            edits.append(PatchEdit(rel_path=rel, search=search, replace=replace, mode=mode))
        if not edits:
            raise PatchApplicationError("JSON 补丁中 edits 列表为空")
        return PatchProposal(
            hypothesis=str(payload.get("hypothesis") or "").strip()[:400],
            rationale=str(payload.get("rationale") or "").strip()[:800],
            edits=tuple(edits),
            model_id=model_id,
            raw_output=text,
            latency_ms=latency_ms,
        )

    # 2. 回退解析 SEARCH/REPLACE 块
    matches = list(_SEARCH_REPLACE_RE.finditer(text))
    if matches:
        edits = []
        for m in matches:
            rel = normalize_rel_path(m.group("path").strip().strip("`\"'"))
            if not rel:
                raise PatchApplicationError("SEARCH/REPLACE 块缺少有效 FILE 路径")
            edits.append(
                PatchEdit(
                    rel_path=rel,
                    search=m.group("search"),
                    replace=m.group("replace"),
                    mode="search_replace",
                )
            )
        hyp_m = re.search(r"(?:HYPOTHESIS|假设)[:：]\s*(.+)", text)
        rat_m = re.search(r"(?:RATIONALE|原因|思路)[:：]\s*(.+)", text)
        return PatchProposal(
            hypothesis=(hyp_m.group(1).strip()[:400] if hyp_m else ""),
            rationale=(rat_m.group(1).strip()[:800] if rat_m else ""),
            edits=tuple(edits),
            model_id=model_id,
            raw_output=text,
            latency_ms=latency_ms,
        )

    raise PatchApplicationError("无法从模型输出解析有效补丁（既非合法 JSON edits，也未包含 FILE + SEARCH/REPLACE 块）")


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def apply_edits_in_memory(
    base_files: Mapping[str, str],
    edits: tuple[PatchEdit, ...] | list[PatchEdit],
) -> dict[str, str]:
    """在纯内存字典上严格应用补丁（不写磁盘），确保 SEARCH 片段精确且唯一命中。"""
    updated = {normalize_rel_path(k): _normalize_newlines(v) for k, v in base_files.items()}
    for idx, edit in enumerate(edits):
        rel = normalize_rel_path(edit.rel_path)
        if rel not in updated:
            raise PatchApplicationError(f"编辑 #{idx + 1} 目标文件不存在于允许上下文中: {rel}")
        current = updated[rel]
        if edit.mode == "full_file":
            new_text = _normalize_newlines(edit.replace)
            if not new_text.endswith("\n"):
                new_text += "\n"
            updated[rel] = new_text
            continue

        needle = _normalize_newlines(edit.search)
        replacement = _normalize_newlines(edit.replace)
        count = current.count(needle)
        if count == 0:
            raise PatchApplicationError(
                f"编辑 #{idx + 1} 在 `{rel}` 中未找到精确匹配的 SEARCH 片段（前 80 字：{needle[:80]!r}）"
            )
        if count > 1:
            raise PatchApplicationError(
                f"编辑 #{idx + 1} 在 `{rel}` 中命中了 {count} 处相同的 SEARCH 片段，请提供更多上下文确保唯一性"
            )
        updated[rel] = current.replace(needle, replacement, 1)
    return updated


def apply_edits_to_tree(
    root: Path,
    edits: tuple[PatchEdit, ...] | list[PatchEdit],
) -> tuple[dict[str, str], dict[str, str]]:
    """读取目录内目标文件、严格验证并原子写入修改后的文件内容，返回 `(before_map, after_map)`。"""
    root_resolved = Path(root).resolve()
    before_map: dict[str, str] = {}
    for edit in edits:
        rel = normalize_rel_path(edit.rel_path)
        if rel in before_map:
            continue
        target = (root_resolved / rel).resolve()
        try:
            target.relative_to(root_resolved)
        except ValueError as err:
            raise PatchApplicationError(f"路径越界逃逸沙箱目录: {rel}") from err
        if not target.is_file():
            raise PatchApplicationError(f"沙箱中不存在目标文件: {rel}")
        before_map[rel] = target.read_text(encoding="utf-8")

    after_map = apply_edits_in_memory(before_map, edits)
    for rel, content in after_map.items():
        if content != _normalize_newlines(before_map[rel]):
            (root_resolved / rel).write_text(content, encoding="utf-8", newline="\n")
    return {k: _normalize_newlines(v) for k, v in before_map.items()}, after_map


def render_unified_diff(before_files: Mapping[str, str], after_files: Mapping[str, str]) -> str:
    """生成规范化的多文件 Unified Diff（按文件路径排序以保证哈希稳定）。"""
    chunks: list[str] = []
    for rel in sorted(set(before_files) | set(after_files)):
        b_txt = _normalize_newlines(before_files.get(rel, ""))
        a_txt = _normalize_newlines(after_files.get(rel, ""))
        if b_txt == a_txt:
            continue
        diff_lines = list(
            difflib.unified_diff(
                b_txt.splitlines(keepends=True),
                a_txt.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )
        chunks.append("".join(diff_lines))
    return "".join(chunks)


def compute_patch_sha256(diff_text: str) -> str:
    """计算规范化 Unified Diff 的稳定 SHA-256，用于重复候选去重与黑名单拦截。"""
    return hashlib.sha256(_normalize_newlines(diff_text).encode("utf-8")).hexdigest()
