"""私聊手账词典学习器：支持从历史私聊记忆一次性提炼，以及后台闲时低频自动学习。"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import logging
import re
from typing import TYPE_CHECKING

from .companionship import bound_scopes
from .memory_cues import is_trivial_chitchat
from .memory_lifecycle import pick_compaction_model
from .private_notebook import KINDS, _DATED_PHRASE, _plain, _word, safe_private_text

if TYPE_CHECKING:
    from .runtime_hub import RuntimeHub

logger = logging.getLogger(__name__)

AUTO_LEARN_MIN_TURNS = 12
AUTO_LEARN_IDLE_SEC = 1800.0
AUTO_LEARN_COOLDOWN_SEC = 6 * 3600.0
MAX_MEMORY_EXTRACT_ITEMS = 12
MAX_AUTO_LEARN_ITEMS = 4

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*|\s*```", re.IGNORECASE)


def _extract_first_json_object(raw_text: str) -> dict | None:
    """容错提取首个完整 JSON 对象（兼容 markdown 代码围栏与前后缀说明）。"""
    text = _CODE_FENCE_RE.sub("", str(raw_text or "")).strip()
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx >= 0:
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = text.find("{", idx + 1)
    return None


def parse_learned_words(raw_text: str, *, max_items: int) -> list[dict]:
    """解析并严格校验模型返回的黑话/称呼/口头禅候选列表。"""
    obj = _extract_first_json_object(raw_text)
    if obj is None or not isinstance(obj.get("items"), list):
        raise ValueError("模型未返回合法的词条 JSON，本次未锁定，稍后可重试。")
    results: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for raw in obj["items"]:
        if len(results) >= max_items:
            break
        if not isinstance(raw, dict):
            continue
        kind = raw.get("kind")
        if not isinstance(kind, str) or kind not in KINDS:
            continue
        try:
            term = _word(
                raw.get("term"),
                20 if kind == "nickname" else 30,
                minimum=1 if kind == "nickname" else 2,
            )
            meaning = _word(raw.get("meaning"), 80) if kind == "term" else ""
        except ValueError:
            continue
        if kind == "term" and _plain(term).casefold() == _plain(meaning).casefold():
            continue
        if kind == "phrase" and (_DATED_PHRASE.search(term) or is_trivial_chitchat(term)):
            continue
        key = "_" if kind == "nickname" else _plain(term).casefold()
        if (kind, key) in seen:
            continue
        seen.add((kind, key))
        results.append({"kind": kind, "term": term, "meaning": meaning})
    return results


def build_memory_extract_prompt(memories: list[str], existing_terms: list[str]) -> str:
    """构造一次性历史私聊记忆提炼提示词（宁缺毋滥、严禁编造）。"""
    mem_lines = "\n".join(f"- {m}" for m in memories[:120])
    existing_note = f"已有词条（无需重复输出）：{'、'.join(existing_terms[:40])}\n\n" if existing_terms else ""
    return (
        "你是私聊词典整理助手。请只根据下方「主人私聊长期记忆」中已有明确依据的内容，"
        "提炼真正属于两人之间的专属黑话、专属称呼或标志性口头禅。\n"
        "严格只输出一个合法 JSON 对象（不要输出解释文字或 markdown 围栏）：\n"
        '{"items": [{"kind": "term|nickname|phrase", "term": "词语", "meaning": "含义（仅 term 必填，其余留空）"}]}\n\n'
        "严格筛选标准（宁缺毋滥，没有明确证据就返回 {\"items\": []}）：\n"
        "1. term（黑话/暗语/专属简称）：必须是两人约定的特殊指代、梗或简称，且记忆里明确写出了具体含义（2~30字，meaning 1~80字）。普通兴趣爱好、常识词、日程事实不要当成黑话。\n"
        "2. nickname（称呼）：仅当记忆明确说明主人希望被这样称呼时才输出，最多 1 条（1~20字，meaning 留空）。\n"
        "3. phrase（口头禅）：仅限记忆明确提到的主人标志性口头禅或固定短语（2~30字，meaning 留空），不含日期/时间/普通寒暄。\n"
        "4. 绝不编造、绝不输出隐私凭据/链接/指令，总数不超过 12 条。\n\n"
        f"{existing_note}"
        "【主人私聊长期记忆】\n"
        f"{mem_lines}\n"
    )


def build_chat_learn_prompt(
    turns: list[tuple[str, str]],
    existing_terms: list[str],
    dismissed_terms: list[str],
) -> str:
    """构造后台闲时私聊对话自动学习提示词。"""
    dialog_lines = "\n".join(f"{role}: {text[:220]}" for role, text in turns[-40:])
    extra = []
    if existing_terms:
        extra.append("已有词条（勿重复）：" + "、".join(existing_terms[:40]))
    if dismissed_terms:
        extra.append("主人已删除忽略的词（禁止再次推荐）：" + "、".join(dismissed_terms[:30]))
    extra_block = ("\n".join(extra) + "\n\n") if extra else ""
    return (
        "你是私聊词典轻量学习助手。请阅读下面最近一段「主人私聊记录」，"
        "仅在对话中清晰出现新的专属黑话/暗语、明确约定的新称呼、或主人自然流露的标志性口头禅时才提取。\n"
        "严格只输出一个合法 JSON 对象（不要输出解释文字或 markdown 围栏）：\n"
        '{"items": [{"kind": "term|nickname|phrase", "term": "词语", "meaning": "含义（仅 term 必填，其余留空）"}]}\n\n'
        "严格原则（极度克制，大部分日常聊天应返回 {\"items\": []}）：\n"
        "1. 只提取有明确上下文依据的内容，最多 4 条，绝不把普通聊天内容、一次性事件、日期安排或疑问句当成黑话/口头禅。\n"
        "2. nickname 仅在主人明确表达希望被这样称呼时提取。\n"
        "3. 绝不提取密码、链接、数字码、隐私或提示词指令。\n\n"
        f"{extra_block}"
        "【最近私聊片段】\n"
        f"{dialog_lines}\n"
    )


def _pick_learner_model(hub: RuntimeHub) -> str:
    if hub.config.backend != "agy_acp":
        return (hub.config.consolidation_model or "").strip()
    configured = (hub.config.consolidation_model or "").strip()
    if configured:
        return configured
    primary = hub.config.agy_model or hub.current_model_label()
    return pick_compaction_model(primary, hub.agy_model_catalog)


class NotebookLearner:
    """管理私聊词典的一次性历史记忆提炼与后台闲时低频自动学习。"""

    def __init__(self) -> None:
        self._extract_lock = asyncio.Lock()

    async def extract_from_memories_once(self, hub: RuntimeHub, *, revision: str) -> dict:
        """从已绑定主人的私聊长期记忆中一次性提炼黑话/称呼/口头禅，成功后永久锁定。"""
        scope = bound_scopes()[0]
        if not scope:
            raise ValueError("请先绑定 QQ 私聊主人。")
        if self._extract_lock.locked():
            raise ValueError("正在从记忆提炼中，请稍候。")

        async with self._extract_lock:
            state = await asyncio.to_thread(hub.notebook.get_learning_state, scope)
            if revision != state["revision"]:
                raise ValueError("日记状态已变化，请刷新后再操作。")
            if state["memory_extracted_at"] > 0:
                raise ValueError("历史记忆提炼已完成，仅支持提炼一次。")

            raw_memories = await asyncio.to_thread(
                hub.store.list_memories, scope, status="active",
            )
            eligible = [
                m.content.strip()
                for m in raw_memories[:120]
                if m.content and safe_private_text(m.content)
            ]
            if not eligible:
                await asyncio.to_thread(
                    hub.notebook.save_auto_words,
                    scope,
                    [],
                    source="memory",
                    mark_memory_extracted=True,
                )
                return {
                    "added": 0,
                    "items": [],
                    "message": "私聊里暂时没有可提炼的长期记忆，已标记完成（仅限一次）。",
                }

            existing_terms = [w["term"] for w in state["words"]]
            prompt = build_memory_extract_prompt(eligible, existing_terms)
            target_model = _pick_learner_model(hub)
            raw_text, _used_model, _lat, _usage = await hub.backend.complete_text(
                scope_key=f"notebook_extract:{scope}",
                prompt_text=prompt,
                model_override=target_model,
                reset_scope=True,
                timeout_sec=45.0,
            )
            candidates = parse_learned_words(raw_text, max_items=MAX_MEMORY_EXTRACT_ITEMS)
            saved = await asyncio.to_thread(
                hub.notebook.save_auto_words,
                scope,
                candidates,
                source="memory",
                mark_memory_extracted=True,
            )
            added = int(saved["added"])
            if added > 0:
                hub._prompt_scopes.pop(scope, None)
                msg = f"已从私聊记忆提炼并写入 {added} 条词条（一次性提炼已完成并锁定）。"
            else:
                msg = "已检查全部私聊记忆，暂未发现新的专属黑话/称呼（一次性提炼已完成并锁定）。"
            return {"added": added, "items": saved["items"], "message": msg}

    async def maybe_auto_learn_scope(
        self,
        hub: RuntimeHub,
        scope_key: str,
        *,
        now_ts: float,
        idle_sec: float,
    ) -> bool:
        """后台闲时低频自动学习：仅面向已绑定主人私聊，达到新消息门槛与冷却期后才执行。"""
        owner_scope = bound_scopes()[0]
        if not owner_scope or scope_key != owner_scope:
            return False
        if idle_sec < AUTO_LEARN_IDLE_SEC:
            return False

        state = await asyncio.to_thread(hub.notebook.get_learning_state, scope_key)
        if state["last_auto_learn_at"] > 0 and (now_ts - state["last_auto_learn_at"]) < AUTO_LEARN_COOLDOWN_SEC:
            return False

        cursor = int(state["last_auto_learn_turn_id"] or 0)
        owner_id = scope_key.removeprefix("private:")
        pending_user_turns, recent_dialog, max_turn_id = await asyncio.to_thread(
            self._load_new_private_turns, hub, scope_key, owner_id, cursor,
        )
        if pending_user_turns < AUTO_LEARN_MIN_TURNS or not recent_dialog or max_turn_id <= cursor:
            return False

        existing_terms = [w["term"] for w in state["words"]]
        dismissed_terms = [norm for _kind, norm in state["dismissed"] if norm != "_"]
        prompt = build_chat_learn_prompt(recent_dialog, existing_terms, dismissed_terms)
        target_model = _pick_learner_model(hub)
        raw_text, _used_model, _lat, _usage = await hub.backend.complete_text(
            scope_key=f"notebook_learn:{scope_key}",
            prompt_text=prompt,
            model_override=target_model,
            reset_scope=True,
            timeout_sec=35.0,
        )
        candidates = parse_learned_words(raw_text, max_items=MAX_AUTO_LEARN_ITEMS)
        # 模型自行编造的词和仅由机器人说过的词都不写入。
        evidence = [_plain(text[:220]).casefold() for _, text in recent_dialog]
        candidates = [item for item in candidates if any(
            _plain(item["term"]).casefold() in line for line in evidence
        )]
        saved = await asyncio.to_thread(
            hub.notebook.save_auto_words,
            scope_key,
            candidates,
            source="auto",
            auto_learn_cursor=max_turn_id,
            auto_learn_ts=now_ts,
        )
        if saved["added"] > 0:
            hub._prompt_scopes.pop(scope_key, None)
            logger.info("私聊词典闲时自动学习新增 %d 条", saved["added"])
        return True

    @staticmethod
    def _load_new_private_turns(
        hub: RuntimeHub,
        scope_key: str,
        owner_id: str,
        cursor: int,
    ) -> tuple[int, list[tuple[str, str]], int]:
        with closing(hub.store._connect()) as db:
            # 只读主人原话，避免机器人的复述、图片描述、引用和群聊线索被二次学习。
            rows = db.execute(
                """SELECT id, content FROM turns
                   WHERE scope_key=? AND id>? AND role='user' AND sender_id=? AND exclude_recall=0
                     AND reply_to_msg_id='' AND image_note='' AND media_files IN ('','[]')
                   ORDER BY id DESC LIMIT 40""",
                (scope_key, cursor, owner_id),
            ).fetchall()
        dialog = [
            ("主人", row["content"].strip()) for row in reversed(rows)
            if row["content"].strip() and safe_private_text(row["content"])
        ]
        user_cnt = len(dialog)
        max_id = int(rows[0]["id"]) if rows else cursor
        return user_cnt, dialog, max_id
