"""轻量单服务 QQ 入口：同循环托管 WebUI，并接入 RuntimeHub、严格个人合规护栏与 26 张表情包库。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Awaitable, Iterable

import botpy
from botpy.message import C2CMessage, GroupMessage

from .config import AppConfig
from .companionship import bound_scopes, group_pair, incoming_date, owner_in_scope, qq_push_authorized, record_meeting
from .inference_metrics import finalize_trace_stages, record_stage_ms
from .memory_cues import safe_detail
from .persona import sanitize_qq_plain_text
from .private_notebook import notebook_command
from .qq_delivery import Receipt, TypingNotice, receipt, send_text
from .qq_inbox import MAX_TEXT, Batch, Incoming, QQInbox, event_text, expired
from .qq_media import attachment_urls, download_images, extract_media_and_ref, scene_indexes
from .qq_play import DRAW_MEMORY, PRIVATE_ACTIONS, READ_WATCH, draw_memory, play_reply, watch_digest
from .reminder_text import HELP as REMINDER_HELP, command as reminder_command
from .runtime_hub import RuntimeHub
from .special_days import resolve_today_special_days
from .stickers import STICKERS, send_image_bytes, send_sticker
from .webui import WebUIServer

logging.disable(logging.INFO)


def split_qq_reply(text: str, *, max_chunk_chars: int = 1000, max_chunks: int = 4) -> list[str]:
    """将超长 QQ 回复按段落/句末标点智能分段（默认最多 4 段，为表情包预留 msg_seq）。"""
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_chunk_chars or max_chunks <= 1:
        if len(clean) <= max_chunk_chars:
            return [clean]
        return [clean[: max(1, max_chunk_chars - 1)].rstrip() + "…"]

    chunks: list[str] = []
    remaining = clean
    while remaining and len(chunks) < max_chunks - 1:
        if len(remaining) <= max_chunk_chars:
            chunks.append(remaining)
            remaining = ""
            break
        # 靠前的标点不能挤占末段可用的容量。
        remaining_slots = max_chunks - len(chunks) - 1
        min_cut = max(max_chunk_chars // 2, len(remaining) - remaining_slots * max_chunk_chars - 1)
        window = remaining[:max_chunk_chars]
        cut = -1
        for sep in ("\n\n", "\n"):
            pos = window.rfind(sep, min_cut)
            if pos != -1:
                cut = pos + len(sep)
                break
        if cut == -1:
            best_punct = -1
            for ch in ("。", "！", "？", "；", "!", "?"):
                pos = window.rfind(ch, min_cut)
                if pos > best_punct:
                    best_punct = pos
            if best_punct != -1:
                cut = best_punct + 1
        if cut == -1:
            pos = window.rfind(" ", min_cut)
            if pos != -1:
                cut = pos + 1
        if cut == -1:
            cut = max_chunk_chars
        part = remaining[:cut].strip()
        if part:
            chunks.append(part)
        remaining = remaining[cut:].lstrip()

    if remaining:
        if len(remaining) > max_chunk_chars:
            remaining = remaining[: max(1, max_chunk_chars - 1)].rstrip() + "…"
        chunks.append(remaining)
    return chunks


def human_bubble_delay_sec(next_text: str) -> float:
    """拟人打字停顿：按下一条气泡字数动态落在 0.8 ~ 1.8 秒。"""
    return round(min(1.8, max(0.8, 0.55 + len((next_text or "").strip()) * 0.035)), 2)


def prepare_qq_bubbles(
    bubbles: Iterable[str],
    *,
    scope_type: str,
    has_sticker: bool = False,
    reserved: int = 0,
    max_chunk_chars: int = 1000,
) -> list[str]:
    """严守 QQ 被动回复条数上限（单聊 4 / 群聊 5，预留表情包槽位），并自动拆分单条超长气泡。"""
    total_limit = 4 if scope_type == "private" else 5
    max_text_msgs = total_limit - int(has_sticker) - max(0, reserved)
    if max_text_msgs <= 0:
        return []

    expanded: list[str] = []
    originals = [text for raw in bubbles if (text := sanitize_qq_plain_text(raw or ""))]
    for text in originals:
        if len(text) > max_chunk_chars:
            expanded.extend(split_qq_reply(text, max_chunk_chars=max_chunk_chars, max_chunks=max_text_msgs))
        else:
            expanded.append(text)

    if len(expanded) <= max_text_msgs:
        return expanded

    head = expanded[: max_text_msgs - 1]
    merged_tail = "\n".join(expanded[max_text_msgs - 1 :]).strip()
    if len(merged_tail) > max_chunk_chars:
        # 多个短开场之后是长正文时，重新分摊全部气泡，避免最后一句被无谓截断。
        return split_qq_reply("\n".join(originals), max_chunk_chars=max_chunk_chars, max_chunks=max_text_msgs)
    return head + [merged_tail]


class DafeiyuLiteClient(botpy.Client):
    """大肥鱼轻量单服务 QQ 客户端（内置 WebUI 控制台）。"""

    PURE_IMAGE_DEBOUNCE_SEC = 3.5
    REMINDER_POLL_INTERVAL_SEC = 15.0
    FESTIVAL_POLL_INTERVAL_SEC = 300.0
    FESTIVAL_STARTUP_DELAY_SEC = 25.0

    def __init__(self, hub: RuntimeHub, **kwargs) -> None:
        super().__init__(**kwargs)
        self.hub = hub
        self.hub._qq_mode = True
        self.webui = WebUIServer(hub)
        self._webui_started = False
        self._inbox = QQInbox(self._dispatch_batch, on_busy=self._busy_notice)
        if hasattr(self.hub, "register_inbox_busy_probe"):
            self.hub.register_inbox_busy_probe(self._inbox.is_busy)
        self._festival_task: asyncio.Task | None = None
        self._reminder_task: asyncio.Task | None = None

        # 身份与白名单仅从环境变量读取，绝不落盘
        self.owner_private_openid = os.environ.get("QQ_OWNER_PRIVATE_OPENID", "").strip()
        self.owner_group_openid = os.environ.get("QQ_OWNER_GROUP_OPENID", "").strip()
        self.allowed_group_openid = os.environ.get("QQ_GROUP_OPENID", "").strip()
        self.group_name = os.environ.get("QQ_GROUP_NAME", "默认群聊").strip() or "默认群聊"
        self.media_token = None

    async def on_ready(self) -> None:
        # 先完成必要后端初始化（不含阻塞式额度查询），再暴露 WebUI 健康端口，避免裸端口开放被误判就绪
        if not self.hub._started:
            await self.hub.start(warmup_backend=True)
        self.hub.qq_ready = True
        if not self._webui_started:
            port = await self.webui.start()
            self._webui_started = True
            print(
                f"dafeiyu-lite WebUI ready: http://{self.hub.config.webui_host}:{port}/",
                flush=True,
            )
        # 主动消息依赖账号权限与用户设置。未明确开启时只回复当前事件。
        if qq_push_authorized() and (self._festival_task is None or self._festival_task.done()):
            self._festival_task = asyncio.create_task(self._festival_proactive_loop())
        if (qq_push_authorized() and self.owner_private_openid
                and (self._reminder_task is None or self._reminder_task.done())):
            self._reminder_task = asyncio.create_task(self._reminder_loop())
        readiness = self.hub.get_readiness_snapshot()
        print(
            f"dafeiyu-lite QQ READY (backend={self.hub.config.backend}, "
            f"model={self.hub.current_model_label()}, strict_tos_mode={self.hub.config.strict_tos_mode}, "
            f"model_usable={readiness['model_usable']}, quota_state={readiness['quota_state']})",
            flush=True,
        )

    async def close(self) -> None:
        if task := getattr(self, "_reminder_task", None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._reminder_task = None
        if self._festival_task is not None and not self._festival_task.done():
            self._festival_task.cancel()
            await asyncio.gather(self._festival_task, return_exceptions=True)
        self._festival_task = None
        await self._inbox.close()
        self.hub.qq_ready = False
        await self.webui.stop()
        await self.hub.close()
        await super().close()

    async def _reminder_loop(self) -> None:
        """单个轻量轮询器。不为每项任务建定时器，也不调用模型。"""
        while self.hub.qq_ready:
            try:
                if not (self._inbox.pending or self._inbox.tasks):
                    await self._send_due(bound_scopes()[0])
            except Exception as err:
                logging.getLogger(__name__).warning("提醒检查失败 (%s)", type(err).__name__)
            await asyncio.sleep(self.REMINDER_POLL_INTERVAL_SEC)

    async def _send_due(self, scope: str, *, message=None, sequence: int = 1, now_utc=None) -> bool:
        """主动消息只走有权限的 C2C。被动消息仅使用当前主人事件剩余的序号。"""
        proactive = message is None
        if not scope or scope != bound_scopes()[0] or scope != f"private:{self.owner_private_openid}":
            return False
        if proactive:
            if not self.hub.qq_ready or not qq_push_authorized():
                return False
        elif (not 1 <= sequence <= 4 or expired(message) or not getattr(message, "id", "")
              or getattr(message.author, "user_openid", None) != self.owner_private_openid):
            return False
        now = self.hub.get_user_now(now_utc)[0]
        dispatch = self.hub.reminders.claim(scope, now, proactive=proactive)
        if not dispatch:
            return False
        sent = None
        try:
            async with asyncio.timeout(15):
                if proactive:
                    raw = await self.api.post_c2c_message(
                        openid=self.owner_private_openid, msg_type=0, content=dispatch.text,
                    )
                    sent = receipt(raw, dispatch.text)
                else:
                    sent = await send_text(message, dispatch.text, sequence=sequence, max_attempts=1)
        except Exception as err:
            logging.getLogger(__name__).info("QQ 私聊提醒等待补发 (%s)", type(err).__name__)
        finally:
            confirmed = bool(sent and sent.content == dispatch.text)
            self.hub.reminders.finish(scope, dispatch, self.hub.get_user_now(now_utc)[0], confirmed=confirmed)
        if confirmed:
            self.hub.record_qq_delivery(
                scope, content="[私聊提醒]", sticker="", refs=tuple((k, "", "") for k in sent.indexes),
                exclude_recall=True, reset_window=False,
            )
        return confirmed

    async def _festival_proactive_loop(self) -> None:
        """后台定期检查今日是否命中特殊节日/生日；若具备 QQ 主动消息能力则主动送祝福，否则静默降级为被动聊天祝福。"""
        try:
            await asyncio.sleep(float(self.FESTIVAL_STARTUP_DELAY_SEC))
            while self.hub.qq_ready:
                try:
                    await self._check_and_send_proactive_festivals()
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    print(f"Proactive festival watcher error: {type(err).__name__}", flush=True)
                try:
                    await self._check_and_send_proactive_life()
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    print(f"Proactive life watcher error: {type(err).__name__}", flush=True)
                try:
                    await self._check_and_send_proactive_watch_events()
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    print(f"Proactive watch events error: {type(err).__name__}", flush=True)
                await asyncio.sleep(float(self.FESTIVAL_POLL_INTERVAL_SEC))
        except asyncio.CancelledError:
            return

    async def _check_and_send_proactive_festivals(self, *, now_utc=None) -> list[dict]:
        """检查目标作用域今日节日/生日，尝试 QQ 主动推送一次；失败即记录降级被动，绝不死循环重试。"""
        results: list[dict] = []
        if not qq_push_authorized() or not self.hub.config.proactive_festival_enabled or not self.hub.qq_ready:
            return results
        user_dt, _ = self.hub.get_user_now(now_utc=now_utc)
        if not (int(self.hub.config.proactive_festival_hour) <= user_dt.hour < 23):
            return results
        today = user_dt.date()
        today_str = today.isoformat()

        targets: list[tuple[str, str, str, str]] = []
        if self.owner_private_openid:
            targets.append(("private", f"private:{self.owner_private_openid}", self.owner_private_openid, "主人私聊"))
        if self.allowed_group_openid and (not self.hub.config.strict_tos_mode or self.owner_group_openid):
            targets.append(("group", f"group:{self.allowed_group_openid}", self.allowed_group_openid, self.group_name))

        for scope_type, scope_key, target_id, scope_name in targets:
            greet_key = f"festival_greet:{scope_key}:{today_str}"
            attempt_key = f"festival_proactive_attempt:{scope_key}:{today_str}"
            if self.hub.store.get_kv(greet_key) == "1" or self.hub.store.get_kv(attempt_key):
                continue
            custom_days = self.hub.store.list_special_days(scope_key=scope_key, include_disabled=False)
            today_days = resolve_today_special_days(today, custom_days, scope_key=scope_key)
            if not today_days:
                continue
            day_names = "、".join(d.name for d in today_days)
            text = await self.hub.generate_proactive_festival_greeting(
                scope_key=scope_key,
                scope_type=scope_type,
                scope_name=scope_name,
                special_days=today_days,
            )
            if (not qq_push_authorized() or not self.hub.config.proactive_festival_enabled
                    or self.hub.store.get_kv(greet_key) == "1" or not self.hub.qq_ready
                    or self.hub.get_user_now(now_utc=now_utc)[0].date() != today):
                continue
            try:
                if scope_type == "private":
                    resp = await self.api.post_c2c_message(openid=target_id, msg_type=0, content=text)
                else:
                    resp = await self.api.post_group_message(group_openid=target_id, msg_type=0, content=text)
                sent = receipt(resp, text)
                if sent:
                    msg_id = sent.msg_id
                    self.hub.store.set_kv(greet_key, "1")
                    self.hub.store.set_kv(attempt_key, "ok")
                    self.hub.store.append_turn(
                        scope_key,
                        role="assistant",
                        sender_id="dafeiyu",
                        sender_label="大肥鱼",
                        msg_id=msg_id,
                        content=text,
                        message_refs=tuple((idx, text, "") for idx in sent.indexes),
                    )
                    print(f"QQ {scope_type} proactive festival greeting delivered ({day_names})", flush=True)
                    results.append({"scope_key": scope_key, "status": "ok", "days": day_names})
                else:
                    reason = "empty_response"
                    self.hub.store.set_kv(attempt_key, f"fallback_passive:{reason}")
                    print(f"QQ {scope_type} proactive festival fallback to passive ({day_names}: {reason})", flush=True)
                    results.append({"scope_key": scope_key, "status": "fallback_passive", "reason": reason})
            except Exception as err:
                reason = type(err).__name__
                self.hub.store.set_kv(attempt_key, f"fallback_passive:{reason}")
                print(f"QQ {scope_type} proactive festival fallback to passive ({day_names}: {reason})", flush=True)
                results.append({"scope_key": scope_key, "status": "fallback_passive", "reason": reason})
        return results

    async def _check_and_send_proactive_life(self, *, now_utc=None) -> dict | None:
        """克制主动私聊分享驻地生活趣事（默认关闭；受日上限、免打扰与静默时长保护，失败自动记录降级）。"""
        if not qq_push_authorized() or not self.hub.qq_ready or not self.owner_private_openid:
            return None
        scope_key = f"private:{self.owner_private_openid}"

        def candidate():
            if not self.hub.qq_ready or not qq_push_authorized() or self.hub.limiter.lock.locked():
                return None
            pair = (group_pair(self.hub.config)
                    if scope_key == bound_scopes()[0] and not self.hub.config.strict_tos_mode else "")
            return self.hub.life.check_proactive_candidate(
                user_tz=self.hub.config.user_timezone,
                latest_owner_turn_ts=self.hub.store.latest_turn_time(scope_key),
                group_pair=pair, now_utc=now_utc, **self.hub._life_context_kwargs(),
            )

        cand = candidate()
        if not cand:
            return None
        text = await self.hub.generate_proactive_life_message(cand)
        fresh = candidate()
        if not text or not fresh or any(fresh.get(k) != cand.get(k) for k in ("slot_id", "event_at", "today_user")):
            return None
        try:
            resp = await self.api.post_c2c_message(openid=self.owner_private_openid, msg_type=0, content=text)
            sent = receipt(resp, text)
            if sent:
                msg_id = sent.msg_id
                self.hub.life.record_proactive_result(
                    today_user=cand["today_user"],
                    slot_id=cand["slot_id"],
                    event_at=cand.get("event_at"),
                    ok=True,
                    text=text,
                    now_utc=now_utc,
                )
                self.hub.store.append_turn(
                    scope_key,
                    role="assistant",
                    sender_id="dafeiyu",
                    sender_label="大肥鱼",
                    msg_id=msg_id,
                    content=text,
                    message_refs=tuple((idx, text, "") for idx in sent.indexes),
                    exclude_recall=cand["slot_id"] == "group_hurt",
                )
                print(f"QQ private proactive life share delivered ({cand['slot_id']})", flush=True)
                return {"status": "ok", "slot_id": cand["slot_id"], "text": text}
            reason = "empty_response"
            self.hub.life.record_proactive_result(
                today_user=cand["today_user"],
                slot_id=cand["slot_id"],
                event_at=cand.get("event_at"),
                ok=False,
                reason=reason,
                now_utc=now_utc,
            )
            return {"status": "fallback", "reason": reason}
        except Exception as err:
            reason = type(err).__name__
            self.hub.life.record_proactive_result(
                today_user=cand["today_user"],
                slot_id=cand["slot_id"],
                event_at=cand.get("event_at"),
                ok=False,
                reason=reason,
                now_utc=now_utc,
            )
            print(f"QQ private proactive life share fallback ({cand['slot_id']}: {reason})", flush=True)
            return {"status": "fallback", "reason": reason}

    async def _check_and_send_proactive_watch_events(self) -> dict | None:
        """需同时开启 QQ_PROACTIVE_AUTHORIZED 与 proactive_watch_enabled（默认关闭，不限免打扰时段）才主动私聊转达未读盯梢动态；否则静默留待下次聊天顺口提及。"""
        if (not qq_push_authorized() or not self.hub.config.proactive_watch_enabled
                or not self.hub.qq_ready or not self.owner_private_openid):
            return None
        if (self.hub.limiter.lock.locked() or self._inbox.pending or self._inbox.tasks
                or asyncio.get_running_loop().time() < getattr(self, "_watch_retry_at", 0)):
            return None
        unread = self.hub.watch_hub.list_events(unread_only=True, limit=3)
        if not unread:
            return None
        text = watch_digest(unread)
        try:
            resp = await self.api.post_c2c_message(openid=self.owner_private_openid, msg_type=0, content=text)
            sent = receipt(resp, text)
            if sent:
                ids = [int(ev["id"]) for ev in unread]
                self.hub.watch_hub.mark_delivered(ids, via="qq_proactive")
                self.hub.store.append_turn(
                    f"private:{self.owner_private_openid}",
                    role="assistant",
                    sender_id="dafeiyu",
                    sender_label="大肥鱼",
                    msg_id=sent.msg_id,
                    message_refs=tuple((idx, text, "") for idx in sent.indexes),
                    content=text,
                    exclude_recall=True,
                )
                print(f"QQ private proactive watch update delivered (count={len(ids)})", flush=True)
                return {"status": "ok", "count": len(ids)}
        except Exception as err:
            print(f"QQ private proactive watch update fallback to chat mention: {type(err).__name__}", flush=True)
        self._watch_retry_at = asyncio.get_running_loop().time() + 3600
        return None

    async def _bot_login(self, token) -> None:
        await super()._bot_login(token)
        self.media_token = token
        for event, message_type in (
            ("c2c_message_create", C2CMessage),
            ("group_at_message_create", GroupMessage),
        ):
            self._connection.parser[event] = self._media_parser(event, message_type)

    def _media_parser(self, event: str, message_type: type):
        def parse(payload: dict) -> None:
            data = payload.get("d") or {}
            if not isinstance(data, dict) or not data.get("id") or not isinstance(data.get("author"), dict):
                return
            if data["author"].get("bot"):
                return
            urls, quoted, ref_msg_id, ref_raw_text = extract_media_and_ref(data)
            text, kind = event_text(data, has_images=bool(urls))
            if kind == "text" and not (urls or quoted) and (data.get("attachments") or str(data.get("message_type") or "0") != "0"):
                kind = "attachment"  # 未知富媒体的附文不是主人按下发送的独立指令。
            if len(text) > MAX_TEXT and event != "group_at_message_create":
                text, kind = "", "too_long"
            # 只交给旧 SDK 所需字段，避免可空扩展字段让构造函数失败或携带鉴权信息。
            message = message_type(self.api, payload.get("id"), {
                "id": data["id"], "timestamp": data.get("timestamp"), "content": text,
                "author": data["author"], "group_openid": data.get("group_openid"),
            })
            self.ws_dispatch(
                event,
                message,
                image_urls=urls,
                own_urls=attachment_urls(data.get("attachments") or []) if quoted and kind != "card" else (),
                msg_idx=scene_indexes(data).get("msg_idx", ""),
                kind=kind,
                quoted=quoted,
                ref_msg_id=ref_msg_id,
                ref_raw_text=ref_raw_text,
            )

        return parse

    async def on_c2c_message_create(
        self,
        message: C2CMessage,
        *,
        image_urls: tuple[str, ...] = (),
        quoted: bool = False,
        ref_msg_id: str = "",
        ref_raw_text: str = "",
        msg_idx: str = "",
        kind: str = "text",
        own_urls: tuple[str, ...] = (),
    ) -> None:
        sender = getattr(message.author, "user_openid", "") or ""
        allowed, reason = self.hub.check_tos_sender_allowed(
            scope_type="private",
            sender_id=sender,
            owner_private_openid=self.owner_private_openid,
            owner_group_openid=self.owner_group_openid,
        )
        if not allowed:
            print(f"QQ private ignored: {reason}", flush=True)
            return

        content = (message.content or "").strip()
        if not content and not image_urls and not quoted and kind == "text":
            return
        await self._handle_message(
            message=message,
            scope_key=f"private:{sender}",
            scope_type="private",
            scope_name="主人私聊",
            sender_id=sender,
            sender_label=self.hub.get_owner_private_label(),
            is_owner=True,
            msg_id=getattr(message, "id", "") or "",
            content=content,
            image_urls=image_urls,
            quoted=quoted,
            ref_msg_id=ref_msg_id,
            ref_raw_text=ref_raw_text,
            msg_idx=msg_idx,
            kind=kind,
            own_urls=own_urls,
        )

    async def on_group_at_message_create(
        self,
        message: GroupMessage,
        *,
        image_urls: tuple[str, ...] = (),
        quoted: bool = False,
        ref_msg_id: str = "",
        ref_raw_text: str = "",
        msg_idx: str = "",
        kind: str = "text",
        own_urls: tuple[str, ...] = (),
    ) -> None:
        group = getattr(message, "group_openid", "") or ""
        sender = getattr(message.author, "member_openid", "") or ""
        if not group or not sender:
            return
        if not self.allowed_group_openid or group != self.allowed_group_openid:
            return

        allowed, reason = self.hub.check_tos_sender_allowed(
            scope_type="group",
            sender_id=sender,
            owner_private_openid=self.owner_private_openid,
            owner_group_openid=self.owner_group_openid,
        )
        if not allowed:
            print(f"QQ group @ ignored by ToS guardrail: {reason}", flush=True)
            return

        content = re.sub(r"^\s*<@!?[^>]+>\s*", "", message.content or "").strip()
        if not content and not image_urls and not quoted and kind == "text":
            return
        is_owner = bool(self.owner_group_openid and sender == self.owner_group_openid)
        # 发给模型的称呼和诊断界面都不使用平台用户标识的尾号。
        alias = hashlib.sha256(f"{group}/{sender}".encode()).hexdigest()[:6]
        sender_label = self.hub.get_owner_display_name() if is_owner else f"群友({alias})"
        await self._handle_message(
            message=message,
            scope_key=f"group:{group}",
            scope_type="group",
            scope_name=self.group_name,
            sender_id=sender,
            sender_label=sender_label,
            is_owner=is_owner,
            msg_id=getattr(message, "id", "") or "",
            content=content,
            image_urls=image_urls,
            quoted=quoted,
            ref_msg_id=ref_msg_id,
            ref_raw_text=ref_raw_text,
            msg_idx=msg_idx,
            kind=kind,
            own_urls=own_urls,
        )

    def _busy_notice(self, item: Incoming) -> Awaitable[None] | None:
        """队列饱和时同一会话至多每半分钟提示一次，不给过载队列增加更多待处理轮次。"""
        self.hub.qq_health.counts.busy += 1
        now = asyncio.get_running_loop().time()
        deadlines = getattr(self, "_busy_until", {})
        if (now < deadlines.get(item.scope_key, 0) or expired(item.message)
                or (self.hub.config.strict_tos_mode and not item.is_owner)):
            return None
        deadlines[item.scope_key] = now + 30
        self._busy_until = deadlines

        async def notify() -> None:
            await send_text(item.message, "本鱼还在回前面的消息，这一条没排上。等我一下再发吧。", max_attempts=1)

        return notify()

    async def _handle_message(self, **kwargs) -> None:
        recv_started = time.perf_counter()
        item = Incoming(**kwargs)
        if item.kind == "nudge" and not (item.scope_type == "private" and item.is_owner
                                         and self.hub.config.qq_private_play):
            return
        if len(item.content) > MAX_TEXT:
            item.content, item.kind = "", "too_long"
            if isinstance(item.message, (C2CMessage, GroupMessage)):
                item.message.content = ""
        counts = self.hub.qq_health.counts
        if not item.msg_id or expired(item.message):
            counts.expired += 1
            return
        # botpy 重连可能重放。队列中查内存，重启后同时检查 d.id 与 message_scene 的 msg_idx。
        seen = getattr(self, "_seen_incoming", {})
        if any((item.scope_key, idx) in seen or self.hub.store.lookup_ref(item.scope_key, idx)
               for idx in item.indexes):
            counts.duplicates += 1
            return
        if item.scope_type == "private":
            counts.private_events += 1
            self._latest_private_id = item.msg_id
        else:
            counts.group_events += 1
        for idx in item.indexes:
            seen[item.scope_key, idx] = None
            if len(seen) > 1024:
                seen.pop(next(iter(seen)))
        self._seen_incoming = seen
        if owner_in_scope(channel="qq_" + item.scope_type, scope_key=item.scope_key,
                          sender_id=item.sender_id, is_owner=item.is_owner):
            record_meeting(self.hub.store, incoming_date(getattr(item.message, "timestamp", None),
                                                       self.hub.get_user_now()[0]))
        # 真实消息到达时立即让出后台额度查询资源，不等到合并窗口结束
        self.hub.yield_background_quota_refresh()
        if not hasattr(self, "_inbox"):
            self._inbox = QQInbox(self._dispatch_batch, on_busy=self._busy_notice)
            if hasattr(self.hub, "register_inbox_busy_probe"):
                self.hub.register_inbox_busy_probe(self._inbox.is_busy)
        cfg = self.hub.config
        self.hub.qq_health.record_stage("receive", (time.perf_counter() - recv_started) * 1000.0)
        task = self._inbox.submit(
            item, merge_ms=cfg.qq_private_merge_ms if item.scope_type == "private" else cfg.qq_group_merge_ms,
            image_sec=self.PURE_IMAGE_DEBOUNCE_SEC,
        )
        if task:
            await task

    async def _dispatch_batch(self, batch: Batch) -> None:
        # 只有最后一条事件负责被动回复；不同引用、不同人、不同会话不会共用回复凭据。
        item = batch.parts[-1]
        counts = self.hub.qq_health.counts
        if expired(item.message):
            counts.expired += 1
            return
        if item.scope_type == "group" and self.hub.config.strict_tos_mode and not item.is_owner:
            return
        counts.merged_extra += len(batch.parts) - 1
        text, urls = batch.text, batch.urls
        if item.standalone:
            self.hub.store.discard_pending_media(*item.key)
        else:
            # 保留旧版“先问看图、稍后补图”的跨批窗口。批内已经统一等候过，不再额外等 3.5 秒。
            mode, urls, text = self.hub.store.link_pending_media(
                *item.key, text=text, image_urls=urls, now=batch.started
            )
            if mode == "defer_image":
                urls = self.hub.store.consume_pending_images(*item.key, now=batch.started)
        refs = tuple((idx, part.content, f"附带{len(part.image_urls)}张图" if part.image_urls else "")
                     for part in batch.parts for idx in part.indexes)
        loop = asyncio.get_running_loop()
        processing_started = loop.time()
        batch_wait_ms = round(max(0.0, processing_started - batch.started) * 1000, 2)
        trace = {
            "messages": len(batch.parts),
            "delivery": "pending",
            "inbox_ms": round(batch_wait_ms, 1),
            "merge_wait_ms": batch.merge_wait_ms,
            "inbox_queue_wait_ms": batch.scope_queue_wait_ms,
            "stages_ms": {"receive": 0.0, "batch_wait": batch_wait_ms},
            "stage_counts": {"receive": len(batch.parts), "batch_wait": 1},
        }
        await self._process_ready_message(
            item=item, merged_text=text, merged_urls=urls, qq_refs=refs, trace=trace,
        )
        now_done = loop.time()
        trace["qq_processing_ms"] = round(max(0.0, now_done - processing_started) * 1000, 1)
        trace["qq_total_ms"] = round(max(0.0, now_done - batch.started) * 1000, 1)
        finalize_trace_stages(trace)

    async def _quick_reply(self, item: Incoming, refs: tuple, *, text: str = "",
                           suggestions: tuple[str, ...] = (), sticker: str = "", file_name: str = "",
                           transient: bool = False, private_label: str = "") -> Receipt | None:
        """直接互动也走去重和回执，不占模型配额。"""
        body = item.content if not transient else "[本次输入未进入模型]"
        private_view = private_label or {DRAW_MEMORY: "[查看私聊置顶回忆]", READ_WATCH: "[查看未读动态]"}.get(item.content)
        exclude = transient or bool(private_view)
        if private_label:
            body = private_label
        self.hub.store.append_turn(
            item.scope_key, role="user", sender_id=item.sender_id, sender_label=item.sender_label,
            msg_id=item.msg_id, content=body, message_refs=refs, exclude_recall=exclude,
        )
        sent = None
        if sticker:
            sent = await self._try_send_sticker(item.message, sticker, file_name=file_name,
                                                private=item.scope_type == "private", sequence=1)
            if not sent:
                sticker = ""
                text = "本鱼没能把这张表情包发出去。"
        if not sent:
            sent = await send_text(item.message, text, suggestions=suggestions,
                                   http=getattr(self, "http", None), sequence=2 if file_name else 1)
        partial = (file_name and not sticker) or (sent and not sticker and sent.content != text)
        self._count_delivery("unconfirmed" if not sent else "partial" if partial else "ok")
        # 置顶项以后可能被取消或删除，不能在历史和引用索引留下第二份正文。
        content = (private_view or sent.content) if sent else ""
        self.hub.record_qq_delivery(
            item.scope_key, content=content, sticker=sticker,
            refs=tuple((idx, content, sticker) for idx in sent.indexes) if sent else (),
            exclude_recall=exclude, reset_window=True,
        )
        return sent

    def _count_delivery(self, state: str) -> None:
        counts = self.hub.qq_health.counts
        if state == "ok":
            counts.delivered += 1
        elif state == "partial":
            counts.partial += 1
        elif state == "fallback":
            counts.fallback += 1
        else:
            counts.unconfirmed += 1

    async def _process_ready_message(
        self, *, item: Incoming, merged_text: str, merged_urls: tuple[str, ...], qq_refs: tuple, trace: dict,
    ) -> None:
        message, scope_key, scope_type = item.message, item.scope_key, item.scope_type
        kind, quoted, ref_msg_id = item.kind, item.quoted, item.ref_msg_id
        private = scope_type == "private"
        if kind == "too_long" or len(merged_text) > MAX_TEXT:
            await self._quick_reply(item, qq_refs, transient=True,
                                    text=f"这段有点长，本鱼一次能读 {MAX_TEXT} 字。分几段发给我吧，这次没记进对话。")
            return
        if kind in ("no_transcript", "unsupported"):
            text = ("这条语音没带转写，我没听清。方便打字告诉我吗？" if kind == "no_transcript"
                    else "这个附件本鱼还读不了，可以把要看的内容发成文字或图片吗？")
            await self._quick_reply(item, qq_refs, text=text, transient=True)
            return

        direct = kind == "text" and not (quoted or ref_msg_id or item.ref_raw_text or merged_urls)
        owner_text = (direct and private and owner_in_scope(
            channel="qq_private", scope_key=scope_key, sender_id=item.sender_id, is_owner=item.is_owner,
        ))
        if direct and trace.get("messages", 1) == 1 and (task := reminder_command(merged_text)):
            if not owner_text:
                reply = "提醒只在已绑定主人的私聊里设置和查看。"
            elif task["op"] == "help":
                reply = REMINDER_HELP
            else:
                try:
                    now = self.hub.get_user_now()[0]
                    if task["op"] == "list":
                        reply = self.hub.reminders.list_text(now, task.get("page", 1))
                    else:
                        reply = self.hub.reminders.change(task, now, chat_scope=scope_key)
                except ValueError as err:
                    reply = str(err)
            await self._quick_reply(item, qq_refs, text=reply, private_label="[私聊提醒操作]")
            return

        if owner_text and trace.get("messages", 1) == 1:
            command = notebook_command(merged_text)
            if command:
                try:
                    reply = self.hub.notebook.reply(command, self.hub.get_user_now()[0].date())
                except ValueError as err:
                    reply = "日记日期有误，请用“看看昨天的日记”或“看看2026-01-20的日记”。" if command["op"] == "read" else str(err)
                await self._quick_reply(item, qq_refs, text=reply, private_label="[私聊日记操作]")
                return

        if kind == "nudge" and not self.hub.config.qq_private_play:
            return
        if (private and item.is_owner and self.hub.config.qq_private_play and not quoted and not merged_urls
                and (kind == "nudge" or (kind == "text" and merged_text in PRIVATE_ACTIONS))):
            now = asyncio.get_running_loop().time()
            repeated = now - getattr(self, "_last_nudge", -1e9) < 20
            if kind == "nudge" or merged_text == "戳戳大肥鱼":
                self._last_nudge = now
            self.hub.qq_health.counts.interactions += 1
            if merged_text == READ_WATCH:
                events = self.hub.watch_hub.list_events(unread_only=True, limit=4)
                suggestions = ((READ_WATCH,) if len(events) > 3 else ()) + ("看看鱼在干嘛", "看看陪伴日历")
                text = watch_digest(events[:3])
                sent = await self._quick_reply(item, qq_refs, text=text, suggestions=suggestions)
                if events and sent and sent.content == text:
                    self.hub.watch_hub.mark_delivered([ev["id"] for ev in events[:3]], via="chat_query")
                return
            if merged_text == DRAW_MEMORY:
                text, suggestions, self._last_drawn = draw_memory(
                    self.hub, scope_key, getattr(self, "_last_drawn", 0),
                )
            else:
                text, suggestions = play_reply(self.hub, merged_text, repeated=repeated)
            await self._quick_reply(item, qq_refs, text=text, suggestions=suggestions)
            return
        if kind == "text" and not quoted and (merged_text == "表情包测试" or merged_text.startswith("发表情包 ")):
            name = "肥鱼心虚" if merged_text == "表情包测试" else merged_text.removeprefix("发表情包 ").strip()
            stk = self.hub.store.resolve_sticker(name)
            if stk or (name in STICKERS and self.hub.store.get_sticker_by_alias(name) is None):
                await self._quick_reply(item, qq_refs, sticker=stk.alias if stk else name,
                                        file_name=stk.file_name if stk else STICKERS[name])
            else:
                await self._quick_reply(item, qq_refs, text="没有找到这张已启用的表情包，换个名字试试？")
            return

        effective_text = merged_text or (
            "看看这条消息附带的图片。" if merged_urls else
            "请接着我引用的这句话聊聊。" if quoted else "对方只 @ 了你，自然地应一声。"
        )
        notice = None
        notice_task = None
        loop = asyncio.get_running_loop()
        if (private and self.hub.config.qq_private_typing and getattr(self, "http", None)
                and loop.time() >= getattr(self, "_typing_retry_at", 0)):
            notice = TypingNotice(self.http, message)
            notice_task = asyncio.create_task(notice.run())
        try:
            with TemporaryDirectory(prefix="dafeiyu-img-") as folder:
                quoted_ref = self.hub.store.lookup_ref(scope_key, ref_msg_id) if ref_msg_id else None
                if quoted and ((quoted_ref and not quoted_ref.content and not quoted_ref.image_note)
                               or (item.ref_raw_text and not safe_detail(item.ref_raw_text))):
                    merged_urls = item.own_urls
                images = await download_images(self.media_token, merged_urls, Path(folder))
                quoted_has_image = bool(quoted and quoted_ref and quoted_ref.image_note)
                image_status = (f"available:{len(images)}" if images else
                                "unavailable" if merged_urls or quoted_has_image else "none")
                res = await self.hub.chat_turn(
                    channel="qq_private" if private else "qq_group",
                    scope_key=scope_key, scope_type=scope_type, scope_name=item.scope_name,
                    sender_id=item.sender_id, sender_label=item.sender_label, is_owner=item.is_owner,
                    text=effective_text, images=tuple(images), image_status=image_status,
                    msg_id=item.msg_id, ref_msg_id=ref_msg_id, ref_raw_text=item.ref_raw_text,
                    qq_refs=qq_refs,
                    # 某些 103 引用只有标记，缺少原文和编号。仍不能当成主人独立输入。
                    indirect_input=kind != "text" or (quoted and (not merged_text or not (ref_msg_id or item.ref_raw_text))),
                    # 图片（含下载失败）由 chat_turn 逐轮禁写，不改变整个会话的权限。
                    turn_trace=trace,
                    persist_turns=True,
                )
        except Exception as err:
            logging.getLogger(__name__).warning("QQ %s 推理失败 (%s)", scope_type, type(err).__name__)
            res = None
        finally:
            if notice_task:
                notice_task.cancel()
                await asyncio.gather(notice_task, return_exceptions=True)
                if notice.failed:
                    self.hub.qq_health.counts.typing_errors += 1
                    self._typing_retry_at = loop.time() + 1800

        reserved = int(bool(notice and notice.attempted))
        if res is None:
            sent = await send_text(message, "本鱼刚刚脑袋转不过弯来，稍等再试一下。", sequence=reserved + 1,
                                   max_attempts=2)
            trace["delivery"] = "fallback" if sent else "unconfirmed"
            self._count_delivery(trace["delivery"])
            self.hub.record_qq_delivery(
                scope_key, content=sent.content if sent else "", sticker="",
                refs=tuple((idx, "", "") for idx in sent.indexes) if sent else (),
                exclude_recall=True, reset_window=True,
            )
            if sent and owner_text:
                await self._after_private_reply(item, merged_text, reserved + 2, allow_care=False)
            return
        # 主人等回复时又发了新的一轮，给第一条气泡标明在答哪句话。日常对话保持干净。
        reply_to = (item.msg_idx if private and item.msg_id != getattr(self, "_latest_private_id", item.msg_id)
                    and not res.get("exclude_recall") and kind == "text" and safe_detail(merged_text) else "")
        next_seq = await self._deliver_response(
            message, scope_key, scope_type, res, reserved=reserved, trace=trace, reply_to_idx=reply_to,
        )
        if owner_text and trace["delivery"] == "ok":
            await self._after_private_reply(item, merged_text, next_seq, allow_care=True)

    async def _after_private_reply(
        self, item: Incoming, text: str, sequence: int | None, *, allow_care: bool,
    ) -> None:
        """到期提醒不依赖主模型可用性。关心只看主人的原话，不读回复和群聊线索。"""
        if not safe_detail(text):
            return
        try:
            # 只拼接同一私聊、同一发送者的独立文字。整段都要符合严格的场景规则。
            self.hub.reminders.observe(item.scope_key, text.replace("\n", "，"), self.hub.get_user_now()[0],
                                       allow_create=allow_care)
            if sequence and item.msg_id == getattr(self, "_latest_private_id", item.msg_id):
                await self._send_due(item.scope_key, message=item.message, sequence=sequence)
        except Exception as err:
            logging.getLogger(__name__).warning("私聊提醒暂不可用 (%s)", type(err).__name__)

    async def _deliver_response(self, message: object, scope_key: str, scope_type: str,
                                res: dict, *, reserved: int, trace: dict, reply_to_idx: str = "") -> int | None:
        private = scope_type == "private"
        media = res.get("integration_media")
        has_media = bool(isinstance(media, dict) and media.get("b64"))
        has_sticker = bool(res.get("sticker") and res.get("sticker_file")) and not has_media
        raw = res.get("reply_bubbles") or ([res["reply"]] if res.get("reply") else [])
        chunks = prepare_qq_bubbles(raw, scope_type=scope_type, has_sticker=has_media or has_sticker,
                                    reserved=reserved)
        sent_parts: list[Receipt] = []
        send_started = time.perf_counter()
        for seq, chunk in enumerate(chunks, start=1 + reserved):
            if sent_parts:
                await asyncio.sleep(human_bubble_delay_sec(chunk))
            sent = await send_text(message, chunk, sequence=seq, http=getattr(self, "http", None),
                                   reply_to_idx=reply_to_idx if private and not sent_parts else "")
            if not sent:
                break
            if not sent_parts:
                trace["first_send_ms"] = round((time.perf_counter() - send_started) * 1000, 1)
            sent_parts.append(sent)

        image = None
        sticker = ""
        if (has_media or has_sticker) and len(sent_parts) == len(chunks):
            if sent_parts:
                await asyncio.sleep(0.55)
            seq = reserved + len(sent_parts) + 1
            if has_media:
                image = await self._try_send_media_bytes(message, media["b64"], private=private, sequence=seq)
            else:
                image = await self._try_send_sticker(message, res["sticker"], file_name=res["sticker_file"],
                                                     private=private, sequence=seq)
                if image:
                    sticker = res["sticker"]
        if image and not sent_parts:
            trace["first_send_ms"] = round((time.perf_counter() - send_started) * 1000, 1)
        if not chunks and not image:
            # 纯配图上传失败时仍给用户明确反馈。已尝试的富媒体序号不复用。
            attempted_media = has_media or has_sticker
            text = ("这张图没有收到 QQ 的发送确认，方便再试一次吗？" if attempted_media
                    else "本鱼刚才没接上话，再说一次好吗？")
            fallback = await send_text(message, text, sequence=reserved + 1 + int(attempted_media), max_attempts=2)
            if fallback:
                trace["first_send_ms"] = round((time.perf_counter() - send_started) * 1000, 1)
            send_confirm_ms = round((time.perf_counter() - send_started) * 1000, 2)
            record_stage_ms("send_confirm", send_confirm_ms, trace=trace, replace=True)
            self.hub.qq_health.record_stage("send_confirm", send_confirm_ms)
            trace["delivery"] = "fallback" if fallback else "unconfirmed"
            self._count_delivery(trace["delivery"])
            self.hub.record_qq_delivery(
                scope_key, content=text if fallback else "", sticker="",
                refs=tuple((idx, "", "") for idx in fallback.indexes) if fallback else (),
                exclude_recall=True, reset_window=True,
            )
            return
        refs = [(idx, sent.content, "") for sent in sent_parts for idx in sent.indexes]
        if image:
            refs.extend((idx, "", sticker or "配图") for idx in image.indexes)
        content = "\n".join(part.content for part in sent_parts)
        if image and not content and not sticker:
            content = "[配图]"
        # 分段会增删边界空白。比较实际正文，同时识别分段上限与网关重试导致的截断。
        expected = "\n".join(raw)
        text_complete = not raw or "".join(content.split()) == "".join(expected.split())
        complete = (len(sent_parts) == len(chunks) and text_complete
                    and (not (has_media or has_sticker) or image is not None))
        send_confirm_ms = round((time.perf_counter() - send_started) * 1000, 2)
        record_stage_ms("send_confirm", send_confirm_ms, trace=trace, replace=True)
        self.hub.qq_health.record_stage("send_confirm", send_confirm_ms)
        trace["delivery"] = "unconfirmed" if not (sent_parts or image) else "ok" if complete else "partial"
        self._count_delivery(trace["delivery"])
        self.hub.record_qq_delivery(
            scope_key, content=content, sticker=sticker, refs=tuple(refs),
            reply_to_msg_id=reply_to_idx if private and sent_parts else "",
            exclude_recall=bool(res.get("exclude_recall")),
            reset_window=(not (content or sticker) or content != expected or sticker != res.get("sticker", "")),
            greeting=res.get("_qq_greeting"), watch_events=res.get("_qq_watch"),
            hurt_at=res.get("_qq_hurt_at") if complete else None,
        )
        next_seq = reserved + len(sent_parts) + int(bool(image)) + 1
        return next_seq if private and complete and next_seq <= 4 else None

    async def _reply_text_with_retry(
        self, message: object, content: str, *, scope_type: str, sequence: int = 1, max_attempts: int = 3,
    ) -> tuple[bool, str]:
        """保留旧版调用入口。"""
        sent = await send_text(message, content, sequence=sequence, max_attempts=max_attempts)
        return bool(sent), sent.msg_id if sent else ""

    async def _try_send_media_bytes(
        self,
        message: object,
        b64_data: str,
        *,
        caption: str = "",
        private: bool,
        sequence: int = 1,
    ) -> Receipt | None:
        try:
            raw = base64.b64decode(b64_data, validate=True)
            return await send_image_bytes(self.http, message, raw, private=private, sequence=sequence)
        except Exception as err:
            print(f"Plugin media send failed: {type(err).__name__}", flush=True)
            return None

    async def _try_send_sticker(
        self,
        message: object,
        sticker_alias: str,
        *,
        file_name: str,
        private: bool,
        sequence: int = 1,
    ) -> Receipt | None:
        try:
            return await send_sticker(
                self.http,
                message,
                sticker_alias,
                private=private,
                sequence=sequence,
                sticker_dir=self.hub.config.stickers_dir,
                file_name=file_name,
            )
        except Exception as err:
            print(f"Sticker send failed: {type(err).__name__}", flush=True)
            return None


def main() -> None:
    app_id = os.environ["QQ_APP_ID"]
    secret = os.environ.pop("QQ_APP_SECRET")
    config = AppConfig()
    hub = RuntimeHub(config, load_persisted=True)
    # SDK 默认错误日志带请求路径（含用户标识），仅保留本服务的脱敏诊断。
    logging.getLogger("botpy").disabled = True
    client = DafeiyuLiteClient(hub, intents=botpy.Intents(public_messages=True), bot_log=False, ext_handlers=False)
    try:
        client.run(appid=app_id, secret=secret)
    finally:
        asyncio.run(hub.close())


if __name__ == "__main__":
    main()
