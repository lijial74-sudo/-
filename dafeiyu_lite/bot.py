"""轻量单服务 QQ 入口：同循环托管 WebUI，并接入 RuntimeHub、严格个人合规护栏与 26 张表情包库。"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterable

import botpy
from botpy.message import C2CMessage, GroupMessage

from .config import AppConfig
from .companionship import bound_scopes, group_pair, incoming_date, owner_in_scope, qq_push_authorized, record_meeting
from .integrations import sanitize_qq_outbound_urls
from .persona import sanitize_qq_plain_text
from .qq_media import download_images, extract_media_and_ref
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
    min_cut = max_chunk_chars // 2
    while remaining and len(chunks) < max_chunks - 1:
        if len(remaining) <= max_chunk_chars:
            chunks.append(remaining)
            remaining = ""
            break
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
    max_chunk_chars: int = 1000,
) -> list[str]:
    """严守 QQ 被动回复条数上限（单聊 4 / 群聊 5，预留表情包槽位），并自动拆分单条超长气泡。"""
    total_limit = 4 if scope_type == "private" else 5
    max_text_msgs = (total_limit - 1) if has_sticker else total_limit

    expanded: list[str] = []
    for raw in bubbles:
        # 发送前最后一道确定性兜底：剥离 Markdown 符号（幂等，覆盖私聊/群聊/分段/长文拆分全部出口）
        text = sanitize_qq_plain_text((raw or "").strip()).strip()
        if not text:
            continue
        if len(text) > max_chunk_chars:
            expanded.extend(split_qq_reply(text, max_chunk_chars=max_chunk_chars, max_chunks=max_text_msgs))
        else:
            expanded.append(text)

    if len(expanded) <= max_text_msgs:
        return expanded

    head = expanded[: max_text_msgs - 1]
    merged_tail = "\n".join(expanded[max_text_msgs - 1 :]).strip()
    if len(merged_tail) > max_chunk_chars:
        merged_tail = merged_tail[: max(1, max_chunk_chars - 1)].rstrip() + "…"
    return head + [merged_tail]


class DafeiyuLiteClient(botpy.Client):
    """大肥鱼轻量单服务 QQ 客户端（内置 WebUI 控制台）。"""

    PURE_IMAGE_DEBOUNCE_SEC = 3.5
    FESTIVAL_POLL_INTERVAL_SEC = 300.0
    FESTIVAL_STARTUP_DELAY_SEC = 25.0

    def __init__(self, hub: RuntimeHub, **kwargs) -> None:
        super().__init__(**kwargs)
        self.hub = hub
        self.webui = WebUIServer(hub)
        self._webui_started = False
        self._pending_image_tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._festival_task: asyncio.Task | None = None

        # 身份与白名单仅从环境变量读取，绝不落盘
        self.owner_private_openid = os.environ.get("QQ_OWNER_PRIVATE_OPENID", "").strip()
        self.owner_group_openid = os.environ.get("QQ_OWNER_GROUP_OPENID", "").strip()
        self.allowed_group_openid = os.environ.get("QQ_GROUP_OPENID", "").strip()
        self.group_name = os.environ.get("QQ_GROUP_NAME", "默认群聊").strip() or "默认群聊"
        self.media_token = None

    async def on_ready(self) -> None:
        if not self._webui_started:
            self._webui_started = True
            port = await self.webui.start()
            print(
                f"dafeiyu-lite WebUI ready: http://{self.hub.config.webui_host}:{port}/",
                flush=True,
            )
            await self.hub.start(warmup_backend=True)
        self.hub.qq_ready = True
        # 腾讯通用机器人自 2025-04-21 起停止主动推送，不能拿群消息 ID 去回复私聊。
        if qq_push_authorized() and (self._festival_task is None or self._festival_task.done()):
            self._festival_task = asyncio.create_task(self._festival_proactive_loop())
        print(
            f"dafeiyu-lite QQ READY (backend={self.hub.config.backend}, "
            f"model={self.hub.current_model_label()}, strict_tos_mode={self.hub.config.strict_tos_mode})",
            flush=True,
        )

    async def close(self) -> None:
        if self._festival_task is not None and not self._festival_task.done():
            self._festival_task.cancel()
        self._festival_task = None
        for task in list(self._pending_image_tasks.values()):
            task.cancel()
        self._pending_image_tasks.clear()
        self.hub.qq_ready = False
        await self.webui.stop()
        await self.hub.close()
        await super().close()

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
                    print(f"Proactive festival watcher error: {type(err).__name__}: {err}", flush=True)
                try:
                    await self._check_and_send_proactive_life()
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    print(f"Proactive life watcher error: {type(err).__name__}: {err}", flush=True)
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
                if isinstance(resp, dict) and (resp.get("id") or resp.get("timestamp")):
                    msg_id = str(resp.get("id") or "")
                    self.hub.store.set_kv(greet_key, "1")
                    self.hub.store.set_kv(attempt_key, "ok")
                    self.hub.store.append_turn(
                        scope_key,
                        role="assistant",
                        sender_id="dafeiyu",
                        sender_label="大肥鱼",
                        msg_id=msg_id,
                        content=text,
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
            if isinstance(resp, dict) and (resp.get("id") or resp.get("timestamp")):
                msg_id = str(resp.get("id") or "")
                self.hub.life.record_proactive_result(
                    today_user=cand["today_user"],
                    slot_id=cand["slot_id"],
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
                    exclude_recall=cand["slot_id"] == "group_hurt",
                )
                print(f"QQ private proactive life share delivered ({cand['slot_id']})", flush=True)
                return {"status": "ok", "slot_id": cand["slot_id"], "text": text}
            reason = "empty_response"
            self.hub.life.record_proactive_result(
                today_user=cand["today_user"],
                slot_id=cand["slot_id"],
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
                ok=False,
                reason=reason,
                now_utc=now_utc,
            )
            print(f"QQ private proactive life share fallback ({cand['slot_id']}: {reason})", flush=True)
            return {"status": "fallback", "reason": reason}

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
            urls, quoted, ref_msg_id, ref_raw_text = extract_media_and_ref(data)
            message = message_type(self.api, payload.get("id"), data)
            self.ws_dispatch(
                event,
                message,
                image_urls=urls,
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
        if (not content and not image_urls and not quoted) or len(content) > 500:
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
        )

    async def on_group_at_message_create(
        self,
        message: GroupMessage,
        *,
        image_urls: tuple[str, ...] = (),
        quoted: bool = False,
        ref_msg_id: str = "",
        ref_raw_text: str = "",
    ) -> None:
        group = getattr(message, "group_openid", "") or ""
        sender = getattr(message.author, "member_openid", "") or ""
        if not group or not sender:
            return
        if self.allowed_group_openid and group != self.allowed_group_openid:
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
        if (not content and not image_urls and not quoted) or len(content) > 500:
            return
        is_owner = bool(self.owner_group_openid and sender == self.owner_group_openid)
        sender_label = self.hub.get_owner_display_name() if is_owner else f"群友({sender[-6:]})"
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
        )

    def _cancel_pending_image_task(self, key: tuple[str, str]) -> None:
        old = self._pending_image_tasks.pop(key, None)
        if old is not None and not old.done():
            old.cancel()

    async def _handle_message(
        self,
        *,
        message: object,
        scope_key: str,
        scope_type: str,
        scope_name: str,
        sender_id: str,
        sender_label: str,
        is_owner: bool,
        msg_id: str,
        content: str,
        image_urls: tuple[str, ...],
        quoted: bool,
        ref_msg_id: str,
        ref_raw_text: str,
    ) -> None:
        # QQ 可能重复投递同一事件。先挡住正在处理的消息，重启后用本作用域的引用索引排重。
        if msg_id:
            seen = getattr(self, "_seen_incoming", {})
            message_key = (scope_key, msg_id)
            if message_key in seen or self.hub.store.lookup_ref(scope_key, msg_id):
                return
            seen[message_key] = None
            if len(seen) > 512:
                seen.pop(next(iter(seen)))
            self._seen_incoming = seen
        if owner_in_scope(channel="qq_" + scope_type, scope_key=scope_key, sender_id=sender_id, is_owner=is_owner):
            record_meeting(self.hub.store, incoming_date(getattr(message, "timestamp", None),
                                                       self.hub.get_user_now()[0]))
        key = (scope_key, sender_id)

        # 1) 同群同人图文聚合（纯发图先防抖聚合，若超时未补发文字则自动触发看图回复）
        mode, merged_urls, merged_text = self.hub.store.link_pending_media(
            scope_key, sender_id, text=content, image_urls=image_urls
        )
        if mode == "defer_image":
            self._cancel_pending_image_task(key)
            wait_sec = float(self.PURE_IMAGE_DEBOUNCE_SEC)
            print(
                f"QQ {scope_type} pure image buffered (batch={len(image_urls)}), auto-reply in {wait_sec:.1f}s",
                flush=True,
            )

            async def _auto_flush() -> None:
                try:
                    await asyncio.sleep(wait_sec)
                except asyncio.CancelledError:
                    return
                cur_task = asyncio.current_task()
                if self._pending_image_tasks.get(key) is cur_task:
                    self._pending_image_tasks.pop(key, None)
                pending_urls = self.hub.store.consume_pending_images(scope_key, sender_id)
                if not pending_urls:
                    return
                print(f"QQ {scope_type} pure image auto-flush (count={len(pending_urls)})", flush=True)
                await self._process_ready_message(
                    message=message,
                    scope_key=scope_key,
                    scope_type=scope_type,
                    scope_name=scope_name,
                    sender_id=sender_id,
                    sender_label=sender_label,
                    is_owner=is_owner,
                    msg_id=msg_id,
                    merged_text="",
                    merged_urls=pending_urls,
                    quoted=quoted,
                    ref_msg_id=ref_msg_id,
                    ref_raw_text=ref_raw_text,
                )

            self._pending_image_tasks[key] = asyncio.create_task(_auto_flush())
            return

        self._cancel_pending_image_task(key)
        await self._process_ready_message(
            message=message,
            scope_key=scope_key,
            scope_type=scope_type,
            scope_name=scope_name,
            sender_id=sender_id,
            sender_label=sender_label,
            is_owner=is_owner,
            msg_id=msg_id,
            merged_text=merged_text,
            merged_urls=merged_urls,
            quoted=quoted,
            ref_msg_id=ref_msg_id,
            ref_raw_text=ref_raw_text,
        )

    async def _process_ready_message(
        self,
        *,
        message: object,
        scope_key: str,
        scope_type: str,
        scope_name: str,
        sender_id: str,
        sender_label: str,
        is_owner: bool,
        msg_id: str,
        merged_text: str,
        merged_urls: tuple[str, ...],
        quoted: bool,
        ref_msg_id: str,
        ref_raw_text: str,
    ) -> None:
        private = scope_type == "private"

        # 2) 点名表情包短路直发（全库查表，零模型调用）
        if merged_text == "表情包测试" or merged_text.startswith("发表情包 "):
            req_name = "肥鱼心虚" if merged_text == "表情包测试" else merged_text.removeprefix("发表情包 ").strip()
            stk = self.hub.store.resolve_sticker(req_name)
            if stk is not None:
                ok = await self._try_send_sticker(message, stk.alias, file_name=stk.file_name, private=private, sequence=1)
                if ok:
                    self.hub.store.mark_sticker_used(stk.alias)
                else:
                    await message.reply(content="本鱼没能把这张表情包发出去。")
                return
            if req_name in STICKERS:
                await self._try_send_sticker(message, req_name, file_name=STICKERS[req_name], private=private, sequence=1)
                return

        effective_text = merged_text or (
            "对方只 @ 了你，没有附带文字，自然地应一声。" if not merged_urls and not quoted else "看看这条消息附带或引用的图片。"
        )
        with TemporaryDirectory(prefix="dafeiyu-img-") as folder:
            images = await download_images(self.media_token, merged_urls, Path(folder))
            # 区分「确实有图片下载失败 / 引用了带图消息」与「普通纯文字引用」，避免误判 unavailable 导致追问拒答
            quoted_ref = self.hub.store.lookup_ref(scope_key, ref_msg_id) if ref_msg_id else None
            quoted_has_image = bool(
                quoted
                and (
                    (quoted_ref is not None and bool(quoted_ref.image_note))
                    or (quoted_ref is None and not ref_raw_text)
                )
            )
            image_status = (
                f"available:{len(images)}"
                if images
                else ("unavailable" if (merged_urls or quoted_has_image) else "none")
            )
            # 群聊纯文字引用与主人私聊均允许按各自物理隔离作用域自主学习；带图消息不误存临时图注为长记忆
            allow_memory = not merged_urls
            try:
                res = await self.hub.chat_turn(
                    channel="qq_private" if private else "qq_group",
                    scope_key=scope_key,
                    scope_type=scope_type,
                    scope_name=scope_name,
                    sender_id=sender_id,
                    sender_label=sender_label,
                    is_owner=is_owner,
                    text=effective_text,
                    images=tuple(images),
                    image_status=image_status,
                    msg_id=msg_id,
                    ref_msg_id=ref_msg_id,
                    ref_raw_text=ref_raw_text,
                    allow_memory=allow_memory,
                    persist_turns=True,
                )
            except Exception as err:
                detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                print(f"QQ {scope_type} reply failed: {detail}", flush=True)
                await self._reply_text_with_retry(
                    message,
                    "本鱼刚刚脑袋转不过弯来，稍等再试一下。",
                    scope_type=scope_type,
                    max_attempts=2,
                )
                return

        int_media = res.get("integration_media")
        has_int_media = bool(isinstance(int_media, dict) and int_media.get("b64"))
        has_sticker = bool(res["sticker"] and res["sticker_file"])
        raw_bubbles = res.get("reply_bubbles") or ([res["reply"]] if res["reply"] else [])
        chunks = prepare_qq_bubbles(raw_bubbles, scope_type=scope_type, has_sticker=(has_int_media or has_sticker))
        sent_parts: list[tuple[str, str]] = []
        delivered = True
        for seq_idx, chunk in enumerate(chunks, start=1):
            if seq_idx > 1:
                await asyncio.sleep(human_bubble_delay_sec(chunk))
            ok_chunk, chunk_msg_id = await self._reply_text_with_retry(
                message,
                chunk,
                scope_type=scope_type,
                sequence=seq_idx,
                max_attempts=3,
            )
            if not ok_chunk:
                if seq_idx == 1:
                    delivered = False
                else:
                    print(
                        f"QQ {scope_type} chunk {seq_idx}/{len(chunks)} delivery failed after retries: "
                        f"{res['backend']}/{res['model']}",
                        flush=True,
                    )
                break
            sent_parts.append((chunk_msg_id, chunk))
        if not delivered:
            self.hub.store.mark_last_assistant_undelivered(scope_key)
            print(
                f"QQ {scope_type} delivery failed after retries: {res['backend']}/{res['model']} {res['latency_ms']}ms",
                flush=True,
            )
            return
        for chunk_msg_id, chunk_text in sent_parts:
            if chunk_msg_id:
                self.hub.store.save_ref(
                    scope_key,
                    msg_id=chunk_msg_id,
                    sender_label="大肥鱼",
                    content="" if res.get("exclude_recall") else chunk_text,
                )
        if has_int_media:
            if sent_parts:
                await asyncio.sleep(0.55)
            await self._try_send_media_bytes(
                message,
                str(int_media.get("b64") or ""),
                caption=str(int_media.get("caption") or ""),
                private=private,
                sequence=(len(sent_parts) + 1) if sent_parts else 1,
            )
        elif has_sticker:
            if sent_parts:
                await asyncio.sleep(0.55)
            await self._try_send_sticker(
                message,
                res["sticker"],
                file_name=res["sticker_file"],
                private=private,
                sequence=(len(sent_parts) + 1) if sent_parts else 1,
            )

        print(
            f"QQ {scope_type} ok: {res['backend']}/{res['model']} "
            f"{res['latency_ms']}ms sticker={res['sticker'] or '-'}",
            flush=True,
        )

    async def _reply_text_with_retry(
        self,
        message: object,
        content: str,
        *,
        scope_type: str,
        sequence: int = 1,
        max_attempts: int = 3,
    ) -> tuple[bool, str]:
        """可靠发送 QQ 文本回复：检测 botpy 静默超时返回 None 的情况并自动重试；遇未加白外链拦截自动脱敏重发。"""
        send_text = content
        sanitized_once = False
        for attempt in range(1, max_attempts + 1):
            try:
                resp = await message.reply(content=send_text, msg_seq=sequence)
                if isinstance(resp, dict) and (resp.get("id") or resp.get("timestamp")):
                    return True, str(resp.get("id") or "")
                print(
                    f"QQ {scope_type} send returned empty/timeout (attempt {attempt}/{max_attempts})",
                    flush=True,
                )
            except Exception as err:
                err_text = str(err)
                # 若第 2/3 次重试收到 QQ 官方去重码 40054005，说明首次超时请求其实已被服务端成功送达进群
                if attempt > 1 and ("40054005" in err_text or "消息被去重" in err_text):
                    print(
                        f"QQ {scope_type} deduplicated on retry {attempt}/{max_attempts}: previous send already delivered",
                        flush=True,
                    )
                    return True, ""
                # QQ 官方接口拒绝未加白外部 URL（40034005 / 非法链接）：自动脱敏协议头和点号后重试，避免整句回复丢失
                if not sanitized_once and (
                    "40034005" in err_text
                    or "非法链接" in err_text
                    or ("不允许发送" in err_text and "url" in err_text.lower())
                ):
                    cleaned = sanitize_qq_outbound_urls(send_text)
                    if cleaned != send_text:
                        send_text = cleaned
                        sanitized_once = True
                        print(
                            f"QQ {scope_type} outbound URL blocked, auto-sanitized and retrying (attempt {attempt}/{max_attempts})",
                            flush=True,
                        )
                        continue
                print(
                    f"QQ {scope_type} send error (attempt {attempt}/{max_attempts}): {type(err).__name__}: {err}",
                    flush=True,
                )
            if attempt < max_attempts:
                await asyncio.sleep(1.2 * attempt)
        return False, ""

    async def _try_send_media_bytes(
        self,
        message: object,
        b64_data: str,
        *,
        caption: str = "",
        private: bool,
        sequence: int = 1,
    ) -> bool:
        try:
            raw = base64.b64decode(b64_data, validate=True)
            await send_image_bytes(self.http, message, raw, private=private, sequence=sequence)
            return True
        except Exception as err:
            print(f"Plugin media send failed ({caption or 'image'}): {type(err).__name__}", flush=True)
            return False

    async def _try_send_sticker(
        self,
        message: object,
        sticker_alias: str,
        *,
        file_name: str,
        private: bool,
        sequence: int = 1,
    ) -> bool:
        try:
            await send_sticker(
                self.http,
                message,
                sticker_alias,
                private=private,
                sequence=sequence,
                sticker_dir=self.hub.config.stickers_dir,
                file_name=file_name,
            )
            return True
        except Exception as err:
            print(f"Sticker send failed ({sticker_alias}): {type(err).__name__}", flush=True)
            return False


def main() -> None:
    app_id = os.environ["QQ_APP_ID"]
    secret = os.environ.pop("QQ_APP_SECRET")
    config = AppConfig()
    hub = RuntimeHub(config, load_persisted=True)
    client = DafeiyuLiteClient(hub, intents=botpy.Intents(public_messages=True))
    try:
        client.run(appid=app_id, secret=secret)
    finally:
        asyncio.run(hub.close())


if __name__ == "__main__":
    main()
