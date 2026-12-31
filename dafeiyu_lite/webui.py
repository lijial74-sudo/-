"""内置轻量 WebUI 服务器（基于 aiohttp，严格绑定 127.0.0.1）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import re
import secrets
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import quote

from aiohttp import web

from . import __version__, new_year
from .config import AppConfig
from .self_updater import SelfUpdateError
from .life_engine import InteractionCooldown
from .companionship import MeetingConflict, qq_push_authorized
from .memory_backup import MAX_UPLOAD_BYTES
from .qq_media import image_extension
from .runtime_hub import RuntimeHub
from .rsi import PatrolLockError, RsiWebService
from .stickers import STICKERS
from .storage import MemoryRecord, StickerRecord, TurnRecord
from .web_auth import ConsoleAuth

ASSETS_DIR = Path(__file__).resolve().parent / "web_assets"
ALLOWED_STICKER_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def _sticker_to_dict(s: StickerRecord) -> dict:
    return {
        "id": s.id,
        "legacy_id": s.legacy_id,
        "alias": s.alias,
        "file_name": s.file_name,
        "fmt": s.fmt,
        "is_exclusive": s.is_exclusive,
        "tags": s.tags,
        "scene": s.scene,
        "description": s.description,
        "enabled": s.enabled,
        "usage_count": s.usage_count,
    }


def _memory_to_dict(m: MemoryRecord) -> dict:
    return {
        "id": m.id,
        "scope_key": m.scope_key,
        "source": m.source,
        "category": m.category,
        "content": m.content,
        "status": m.status,
        "supersedes_id": m.supersedes_id,
        "pinned": m.pinned,
        "trigger_tags": m.trigger_tags,
        "tier": m.tier,
        "tier_name": m.tier_name,
        "importance": m.importance,
        "subject": m.subject,
        "recall_count": m.recall_count,
        "last_recalled_at": m.last_recalled_at,
        "pending_mythos": m.pending_mythos,
        "tier_locked": m.tier_locked,
        "expires_at": m.expires_at,
        "created_at": m.created_at,
        "updated_at": m.updated_at,
    }


def _turn_to_dict(
    t: TurnRecord,
    *,
    sticker_map: dict[str, str] | None = None,
    media_dir: Path | None = None,
    ref_map: dict[str, dict] | None = None,
) -> dict:
    s_fname = ""
    if t.sticker:
        s_fname = (sticker_map or {}).get(t.sticker) or STICKERS.get(t.sticker, "")
    media_items = [
        {
            "file_name": fn,
            "url": f"/api/turn-media/{quote(fn)}",
            "exists": bool(media_dir and (media_dir / fn).is_file()),
        }
        for fn in t.media_files
    ]
    reply_to = None
    if t.reply_to_msg_id:
        ref = (ref_map or {}).get(t.reply_to_msg_id)
        if ref:
            reply_to = {
                "msg_id": ref.get("msg_id") or t.reply_to_msg_id,
                "turn_id": int(ref.get("turn_id") or 0),
                "sender_label": str(ref.get("sender_label") or ""),
                "content": str(ref.get("content") or "")[:240],
                "image_note": str(ref.get("image_note") or ""),
            }
        else:
            reply_to = {
                "msg_id": t.reply_to_msg_id,
                "turn_id": 0,
                "sender_label": "",
                "content": "",
                "image_note": "",
            }
    return {
        "id": t.id,
        "role": t.role,
        "sender_id": t.sender_id,
        "sender_label": t.sender_label,
        "msg_id": t.msg_id,
        "reply_to_msg_id": t.reply_to_msg_id,
        "reply_to": reply_to,
        "content": t.content,
        "image_note": t.image_note,
        "media_files": media_items,
        "sticker": t.sticker,
        "sticker_file_name": s_fname,
        "sticker_url": f"/stickers/{quote(s_fname)}" if s_fname else "",
        "created_at": t.created_at,
    }


class WebUIServer:
    """dafeiyu-lite 本地管理与试聊控制台。"""

    def __init__(self, hub: RuntimeHub) -> None:
        self.hub = hub
        self._backup_lock = asyncio.Lock()
        self.rsi_service = RsiWebService(hub)
        self.app = self._build_app()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    def _invalidate_status_cache(self) -> None:
        fn = getattr(self.hub, "invalidate_status_cache", None)
        if callable(fn):
            fn()

    def _build_app(self) -> web.Application:
        auth = ConsoleAuth()
        app = web.Application(client_max_size=MAX_UPLOAD_BYTES, middlewares=[auth.middleware()])
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/assets/{file_name}", self._handle_asset_file)
        app.router.add_get("/assets/pet/{file_name}", self._handle_pet_asset_file)
        app.router.add_get("/stickers/{file_name}", self._handle_sticker_file)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_post("/api/backend", self._handle_switch_backend)
        app.router.add_post("/api/routing", self._handle_save_routing)
        app.router.add_post("/api/routing/clear-cooldown", self._handle_clear_routing_cooldown)
        app.router.add_post("/api/quota/refresh", self._handle_quota_refresh)
        app.router.add_post("/api/sessions/reset", self._handle_sessions_reset)

        app.router.add_get("/api/persona", self._handle_get_persona)
        app.router.add_post("/api/persona", self._handle_save_persona)
        app.router.add_post("/api/persona/rollback", self._handle_rollback_persona)

        app.router.add_get("/api/stickers", self._handle_list_stickers)
        app.router.add_post("/api/stickers", self._handle_upload_sticker)
        app.router.add_patch("/api/stickers/{sid}", self._handle_update_sticker)
        app.router.add_delete("/api/stickers/{sid}", self._handle_delete_sticker)

        app.router.add_get("/api/memories", self._handle_list_memories)
        app.router.add_post("/api/memories", self._handle_add_memory)
        app.router.add_post("/api/memories/similar", self._handle_similar_memories)
        app.router.add_get("/api/memories/export", self._handle_export_memories)
        app.router.add_post("/api/memories/import", self._handle_import_memories)
        app.router.add_get("/api/memories/backups", self._handle_list_memory_backups)
        app.router.add_post("/api/memories/backups", self._handle_create_memory_backup)
        app.router.add_post("/api/memories/backups/settings", self._handle_memory_backup_settings)
        app.router.add_get("/api/memories/backups/{name}/download", self._handle_download_memory_backup)
        app.router.add_post("/api/memories/backups/{name}/restore", self._handle_restore_memory_backup)
        app.router.add_delete("/api/memories/backups/{name}", self._handle_delete_memory_backup)
        app.router.add_get("/api/memories/{mid}/history", self._handle_memory_history)
        app.router.add_post("/api/memories/{mid}/restore", self._handle_restore_memory)
        app.router.add_patch("/api/memories/{mid}", self._handle_update_memory)
        app.router.add_delete("/api/memories/{mid}", self._handle_delete_memory)
        app.router.add_get("/api/memory/lifecycle", self._handle_get_memory_lifecycle)
        app.router.add_post("/api/memory/compact", self._handle_compact_memory)
        app.router.add_post("/api/memory/consolidate", self._handle_consolidate_memory)
        app.router.add_post("/api/memory/reconcile", self._handle_reconcile_memory)
        app.router.add_post("/api/memory/dossiers/distill", self._handle_distill_entity_dossiers)
        app.router.add_post("/api/memory/graph/backfill", self._handle_backfill_memory_graph)
        app.router.add_post("/api/memory/classify-tiers", self._handle_classify_memory_tiers)
        app.router.add_post("/api/memory/consolidation-logs/{log_id}/revert", self._handle_revert_consolidation)

        app.router.add_get("/api/turns", self._handle_list_turns)
        app.router.add_get("/api/turns/history", self._handle_turns_history)
        app.router.add_get("/api/turn-media/{file_name}", self._handle_turn_media_file)
        app.router.add_delete("/api/turns", self._handle_clear_turns)

        app.router.add_get("/api/guardrails", self._handle_get_guardrails)
        app.router.add_post("/api/guardrails", self._handle_save_guardrails)
        app.router.add_get("/api/special-days", self._handle_list_special_days)
        app.router.add_post("/api/special-days", self._handle_add_special_day)
        app.router.add_delete("/api/special-days/{sd_id}", self._handle_delete_special_day)
        app.router.add_post("/api/special-days/sync-memories", self._handle_sync_special_days)
        app.router.add_get("/api/vectors/status", self._handle_get_vectors_status)
        app.router.add_post("/api/vectors/rebuild", self._handle_rebuild_vectors)
        app.router.add_get("/api/changelog", self._handle_get_changelog)
        app.router.add_get("/api/integrations", self._handle_list_integrations)
        app.router.add_get("/api/integrations/catalog", self._handle_integrations_catalog)
        app.router.add_post("/api/integrations/plugins/install", self._handle_install_integration_plugin)
        app.router.add_post("/api/integrations/plugins/upload", self._handle_upload_integration_plugin)
        app.router.add_delete("/api/integrations/plugins/{plugin_id}", self._handle_uninstall_integration_plugin)
        app.router.add_post("/api/integrations/now-playing", self._handle_update_now_playing)
        app.router.add_post("/api/integrations/{service_id}", self._handle_update_integration)
        app.router.add_get("/api/integrations/{service_id}/data/{data_key}", self._handle_integration_public_data)
        app.router.add_post("/api/integrations/{service_id}/oauth", self._handle_integration_oauth)
        app.router.add_post("/api/integrations/{service_id}/qr/start", self._handle_integration_qr_start)
        app.router.add_post("/api/integrations/{service_id}/qr/poll", self._handle_integration_qr_poll)
        app.router.add_post("/api/integrations/{service_id}/test", self._handle_test_integration)
        app.router.add_delete("/api/integrations/{service_id}/secrets", self._handle_clear_integration_secrets)
        app.router.add_get("/api/watch-tasks", self._handle_list_watch_tasks)
        app.router.add_post("/api/watch-tasks/settings", self._handle_watch_tasks_settings)
        app.router.add_post("/api/watch-tasks/{task_id}/toggle", self._handle_toggle_watch_task)
        app.router.add_post("/api/watch-tasks/{task_id}/poll", self._handle_poll_watch_task)
        app.router.add_delete("/api/watch-tasks/{task_id}", self._handle_delete_watch_task)
        app.router.add_post("/api/watch-tasks/events/mark-read", self._handle_mark_watch_events_read)
        app.router.add_get("/api/self-updater/health", self._handle_updater_health)
        app.router.add_get("/api/self-updater/status", self._handle_self_updater_status)
        app.router.add_post("/api/self-updater/settings", self._handle_self_updater_settings)
        app.router.add_post("/api/self-updater/check", self._handle_self_updater_check)
        app.router.add_post("/api/self-updater/reset-staging", self._handle_self_updater_reset_staging)
        app.router.add_post("/api/self-updater/run", self._handle_self_updater_run)
        app.router.add_post("/api/self-updater/rollback", self._handle_self_updater_rollback)
        app.router.add_get("/api/rsi/status", self._handle_rsi_status)
        app.router.add_post("/api/rsi/settings", self._handle_rsi_settings)
        app.router.add_post("/api/rsi/scan", self._handle_rsi_scan)
        app.router.add_post("/api/rsi/proposals/generate", self._handle_rsi_proposals_generate)
        app.router.add_get("/api/rsi/proposals/{pid}/diff", self._handle_rsi_proposal_diff)
        app.router.add_post("/api/rsi/proposals/{pid}/regenerate", self._handle_rsi_proposal_regenerate)
        app.router.add_post("/api/rsi/proposals/{pid}/test", self._handle_rsi_proposal_approve)
        app.router.add_post("/api/rsi/proposals/{pid}/approve", self._handle_rsi_proposal_approve)
        app.router.add_post("/api/rsi/proposals/{pid}/dismiss", self._handle_rsi_proposal_dismiss)
        app.router.add_post("/api/rsi/proposals/{pid}/rollback", self._handle_rsi_proposal_rollback)
        app.router.add_post("/api/rsi/feedback", self._handle_rsi_feedback_add)
        app.router.add_post("/api/rsi/feedback/{fid}/ignore", self._handle_rsi_feedback_ignore)
        app.router.add_post("/api/rsi/run", self._handle_rsi_run)
        app.router.add_get("/api/rsi/candidates/{cid}/diff", self._handle_rsi_candidate_diff)
        app.router.add_delete("/api/rsi/candidates/{cid}", self._handle_rsi_candidate_delete)
        app.router.add_get("/api/gemini-credentials", self._handle_get_gemini_credentials)
        app.router.add_post("/api/gemini-credentials", self._handle_save_gemini_credentials)
        app.router.add_post("/api/gemini-credentials/test", self._handle_test_gemini_credentials)
        app.router.add_delete("/api/gemini-credentials", self._handle_clear_gemini_credentials)
        app.router.add_get("/api/reminders", self._handle_reminders)
        app.router.add_post("/api/reminders", self._handle_update_reminders)
        app.router.add_get("/api/notebook", self._handle_notebook)
        app.router.add_post("/api/notebook", self._handle_update_notebook)
        app.router.add_post("/api/notebook/extract-memories", self._handle_extract_notebook_memories)
        app.router.add_post("/api/notebook/diary/generate", self._handle_generate_diary_story)
        app.router.add_get("/api/private/notebook", self._handle_notebook)
        app.router.add_post("/api/private/notebook", self._handle_update_notebook)
        app.router.add_post("/api/private/notebook/diary/generate", self._handle_generate_diary_story)
        app.router.add_get("/api/cognition", self._handle_get_cognition)
        app.router.add_get("/api/cognition/regions", self._handle_get_cognition_regions)
        app.router.add_post("/api/cognition/profile", self._handle_save_cognition_profile)
        app.router.add_post("/api/cognition/map-keys", self._handle_save_cognition_map_keys)
        app.router.add_delete("/api/cognition/map-keys", self._handle_clear_cognition_map_key)
        app.router.add_post("/api/cognition/map-keys/test", self._handle_test_cognition_map_key)
        app.router.add_post("/api/cognition/geocode", self._handle_geocode_owner_address)
        app.router.add_post("/api/cognition/nearby-test", self._handle_test_cognition_nearby)
        app.router.add_post("/api/cognition/impression/refresh", self._handle_refresh_cognition_impression)
        app.router.add_get("/api/life", self._handle_get_life)
        app.router.add_post("/api/life/interact", self._handle_life_interact)
        app.router.add_post("/api/life/settings", self._handle_life_settings)
        app.router.add_post("/api/life/meeting/confirm", self._handle_confirm_meeting)
        app.router.add_post("/api/life/deployed/confirm", self._handle_confirm_deployed)
        app.router.add_post("/api/sandbox/chat", self._handle_sandbox_chat)
        new_year.register(app, ASSETS_DIR)
        return app

    async def start(self) -> int:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.hub.config.webui_host, self.hub.config.webui_port)
        await self._site.start()
        self.rsi_service.start_scheduler()
        return int(self.hub.config.webui_port)

    async def stop(self) -> None:
        await self.rsi_service.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _handle_index(self, _request: web.Request) -> web.Response:
        html = (ASSETS_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("__ASSET_VERSION__", __version__)
        return web.Response(
            text=html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def _handle_asset_file(self, request: web.Request) -> web.StreamResponse:
        raw_name = request.match_info["file_name"]
        clean_name = Path(raw_name).name
        if clean_name != raw_name or Path(clean_name).suffix.lower() not in {".css", ".js", ".svg", ".png"}:
            raise web.HTTPBadRequest(text="非法静态资源名")
        path = ASSETS_DIR / clean_name
        if not path.is_file():
            raise web.HTTPNotFound(text="静态资源不存在")
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def _handle_pet_asset_file(self, request: web.Request) -> web.StreamResponse:
        raw_name = request.match_info["file_name"]
        clean_name = Path(raw_name).name
        if clean_name != raw_name or Path(clean_name).suffix.lower() != ".webm":
            raise web.HTTPBadRequest(text="非法桌宠动画资源名")
        path = ASSETS_DIR / "pet" / clean_name
        if not path.is_file():
            raise web.HTTPNotFound(text="桌宠动画资源不存在")
        return web.FileResponse(
            path,
            headers={"Cache-Control": "public, max-age=604800"},
        )

    async def _handle_sticker_file(self, request: web.Request) -> web.StreamResponse:
        raw_name = request.match_info["file_name"]
        clean_name = Path(raw_name).name
        if clean_name != raw_name or Path(clean_name).suffix.lower() not in ALLOWED_STICKER_EXTS:
            raise web.HTTPBadRequest(text="非法文件名")
        path = self.hub.config.stickers_dir / clean_name
        if path.is_symlink() or not path.is_file():
            raise web.HTTPNotFound(text="表情包文件不存在")
        return web.FileResponse(path)

    async def _handle_status(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                **self.hub.get_status_snapshot(),
                "new_year_2027": new_year.pending(request),
            },
            headers={"Cache-Control": "no-store", "Vary": "Cookie"},
        )

    async def _handle_switch_backend(self, request: web.Request) -> web.Response:
        body = await request.json()
        backend = str(body.get("backend") or "").strip()
        model = str(body.get("model") or "").strip()
        try:
            snap = await self.hub.switch_backend(backend, model)
            return web.json_response({"ok": True, "status": snap})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_save_routing(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            routing = self.hub.update_routing_config(body)
            return web.json_response({"ok": True, "routing": routing, "status": self.hub.get_status_snapshot()})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_clear_routing_cooldown(self, _request: web.Request) -> web.Response:
        routing = self.hub.clear_routing_cooldowns()
        return web.json_response({"ok": True, "routing": routing, "status": self.hub.get_status_snapshot()})

    async def _handle_quota_refresh(self, _request: web.Request) -> web.Response:
        try:
            snap = await self.hub.refresh_quota()
            return web.json_response({"ok": True, "quota": snap.to_dict()})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_sessions_reset(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        await self.hub.reset_sessions(scope_key)
        return web.json_response({"ok": True})

    async def _handle_get_persona(self, _request: web.Request) -> web.Response:
        text = self.hub.get_persona()
        path = self.hub.config.persona_path
        template = path.with_name(f"{path.stem}.example{path.suffix}")
        return web.json_response(
            {
                "text": text,
                "template": template.read_text(encoding="utf-8").strip() if template.is_file() else "",
                "bytes": len(text.encode("utf-8")),
                "chars": len(text),
                "backups": self.hub.list_persona_backups(),
            }
        )

    async def _handle_save_persona(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            res = self.hub.save_persona(str(body.get("text") or ""))
            return web.json_response({"ok": True, **res, "backups": self.hub.list_persona_backups()})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_rollback_persona(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            content = self.hub.rollback_persona(str(body.get("backup") or ""))
            return web.json_response(
                {
                    "ok": True,
                    "text": content,
                    "bytes": len(content.encode("utf-8")),
                    "backups": self.hub.list_persona_backups(),
                }
            )
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_list_stickers(self, request: web.Request) -> web.Response:
        q = request.query.get("q", "")
        only_enabled = request.query.get("enabled") == "1"
        items = [_sticker_to_dict(s) for s in self.hub.store.list_stickers(only_enabled=only_enabled, q=q)]
        return web.json_response({"items": items})

    async def _handle_upload_sticker(self, request: web.Request) -> web.Response:
        reader = await request.multipart()
        fields: dict[str, str] = {}
        file_bytes = b""
        orig_name = ""
        async for part in reader:
            if part.name == "file":
                orig_name = part.filename or "upload.png"
                file_bytes = await part.read(decode=False)
            else:
                fields[part.name] = (await part.text()).strip()

        if not 0 < len(file_bytes) <= 10 * 1024 * 1024:
            return web.json_response({"ok": False, "error": "图片大小必须在 1B ~ 10MB 之间"}, status=400)

        # 优先通过真实文件魔数识别图片格式，兼容手机相册无后缀名 / .jfif / 异常扩展名上传
        ext = image_extension(file_bytes)
        raw_ext = Path(orig_name).suffix.lower()
        if not ext:
            hint = raw_ext or "未知格式"
            return web.json_response(
                {"ok": False, "error": f"不支持的图片格式（{hint}），请上传 jpg / png / gif / webp 图片"},
                status=400,
            )

        raw_stem = Path(orig_name).stem.strip()
        if raw_stem.lower() in ("", "image", "blob", "upload", "file"):
            raw_stem = f"肥鱼新图_{secrets.token_hex(4)}"
        alias = fields.get("alias") or raw_stem
        if self.hub.store.get_sticker_by_alias(alias):
            return web.json_response({"ok": False, "error": "别名已存在，请更换别名或编辑原表情。"}, status=409)
        safe_stem = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', "_", alias).strip()[:52] or "sticker"
        folder = self.hub.config.stickers_dir
        folder.mkdir(parents=True, exist_ok=True)
        # 别名改过、清洗后重名或旧文件遗留时都不能覆盖另一张图片。
        target = folder / f"{safe_stem}{ext}"
        if target.exists() or target.is_symlink() or target.name in self.hub.store.sticker_file_map().values():
            target = folder / f"{safe_stem}-{secrets.token_hex(6)}{ext}"
        stream = target.open("xb")
        try:
            with stream:
                stream.write(file_bytes)
            sid = self.hub.store.upsert_sticker(
                alias=alias,
                file_name=target.name,
                fmt=ext.lstrip("."),
                tags=fields.get("tags", ""),
                scene=fields.get("scene", ""),
                description=fields.get("description", ""),
                is_exclusive=True,
                enabled=True,
            )
        except Exception:
            target.unlink(missing_ok=True)
            raise
        rec = self.hub.store.get_sticker_by_id(sid)
        self._invalidate_status_cache()
        self.hub.schedule_vector_sync(delay_sec=0.5)
        return web.json_response({"ok": True, "item": _sticker_to_dict(rec) if rec else None})

    async def _handle_update_sticker(self, request: web.Request) -> web.Response:
        sid = int(request.match_info["sid"])
        body = await request.json()
        alias = body.get("alias") if isinstance(body, dict) else None
        if not isinstance(body, dict) or ("alias" in body and (not isinstance(alias, str) or not alias.strip())):
            return web.json_response({"ok": False, "error": "请填写有效别名。"}, status=400)
        other = self.hub.store.get_sticker_by_alias(alias.strip()) if alias else None
        if other and other.id != sid:
            return web.json_response({"ok": False, "error": "别名已存在，请换一个。"}, status=409)
        rec = self.hub.store.update_sticker(
            sid,
            alias=body.get("alias"),
            tags=body.get("tags"),
            scene=body.get("scene"),
            description=body.get("description"),
            enabled=body.get("enabled"),
        )
        if not rec:
            return web.json_response({"ok": False, "error": "表情包不存在"}, status=404)
        self._invalidate_status_cache()
        self.hub.schedule_vector_sync(delay_sec=0.5)
        return web.json_response({"ok": True, "item": _sticker_to_dict(rec)})

    async def _handle_delete_sticker(self, request: web.Request) -> web.Response:
        sid = int(request.match_info["sid"])
        rec = self.hub.store.delete_sticker(sid)
        if not rec:
            return web.json_response({"ok": False, "error": "表情包不存在"}, status=404)
        self._invalidate_status_cache()
        fpath = self.hub.config.stickers_dir / rec.file_name
        if (Path(rec.file_name).name == rec.file_name and fpath.is_file() and not fpath.is_symlink()
                and rec.file_name not in self.hub.store.sticker_file_map().values()):
            try:
                fpath.unlink()
            except OSError:
                pass
        return web.json_response({"ok": True})

    async def _handle_list_memories(self, request: web.Request) -> web.Response:
        scope_key = request.query.get("scope", "").strip()
        q = request.query.get("q", "").strip()
        raw_source = request.query.get("source", "").strip()
        valid_filters = {
            "learned", "manual", "legacy", "pinned", "mythos", "opus", "sonnet", "pending_mythos",
            "superseded", "archived",
        }
        source = raw_source if raw_source in valid_filters else ""
        if not scope_key:
            scopes = self.hub.console_scopes()
            scope_key = scopes[0]["scope_key"] if scopes else "group:default"
        search_mode = "list"
        if source in ("superseded", "archived"):
            items = self.hub.store.list_inactive_memories(scope_key, status=source, limit=100)
            if q:
                q_low = q.casefold()
                items = [
                    m for m in items
                    if q_low in m.content.casefold()
                    or q_low in (m.subject or "").casefold()
                    or q_low in (m.trigger_tags or "").casefold()
                ]
            search_mode = "inactive"
        elif q:
            query_vec = None
            if self.hub.embedding_client.is_available():
                emb_res = await self.hub.embedding_client.embed_content(
                    text=q,
                    task_type="RETRIEVAL_QUERY",
                    timeout_sec=4.0,
                )
                if emb_res.used and emb_res.vector is not None:
                    query_vec = emb_res.vector
            if query_vec is not None:
                items, _scores = self.hub.store.hybrid_search_memories(
                    scope_key,
                    q,
                    query_vec,
                    model=self.hub.embedding_client.model,
                    dim=self.hub.embedding_client.dim,
                    limit=50,
                    min_vec_score=0.45,
                    include_fallback=False,
                )
                search_mode = "hybrid"
            else:
                items = self.hub.store.search_memories(scope_key, q, limit=50)
                search_mode = "fts"
            if source in ("pinned", "mythos"):
                items = [m for m in items if m.tier == 1 or m.pinned]
            elif source == "opus":
                items = [m for m in items if m.tier == 2]
            elif source == "sonnet":
                items = [m for m in items if m.tier == 3]
            elif source == "pending_mythos":
                items = [m for m in items if m.pending_mythos and m.tier != 1]
            elif source:
                items = [m for m in items if m.source == source]
        else:
            items = self.hub.store.list_memories(
                scope_key,
                status="active",
                source="" if source in ("pinned", "mythos", "opus", "sonnet", "pending_mythos") else source,
                only_pinned=(source in ("pinned", "mythos")),
                tier=(1 if source == "mythos" else 2 if source == "opus" else 3 if source == "sonnet" else None),
                only_pending_mythos=(source == "pending_mythos"),
            )
        counts = self.hub.store.count_memories_by_source(scope_key, status="active")
        tier_counts = self.hub.store.count_memories_by_tier(scope_key, status="active")
        pinned_count = self.hub.store.count_pinned_memories(scope_key, status="active")
        inactive_counts = self.hub.store.count_inactive_memories(scope_key)
        return web.json_response(
            {
                "scope_key": scope_key,
                "search_mode": search_mode,
                "items": [_memory_to_dict(m) for m in items],
                "counts": counts,
                "tier_counts": tier_counts,
                "pinned_count": pinned_count,
                "inactive_counts": inactive_counts,
            }
        )

    @staticmethod
    def _parse_expires_arg(body: dict) -> tuple[bool, float]:
        if "expires_in_days" in body:
            raw = body.get("expires_in_days")
            if isinstance(raw, bool):
                return False, 0.0
            if raw in (None, "", 0, "0"):
                return True, 0.0
            try:
                if isinstance(raw, float) and not math.isfinite(raw):
                    return False, 0.0
                days = int(raw)
                if days <= 0:
                    return False, 0.0
                days = min(365, days)
                return True, time.time() + days * 86400.0
            except (TypeError, ValueError, OverflowError):
                return False, 0.0
        if "expires_at" in body:
            raw = body.get("expires_at")
            if isinstance(raw, bool):
                return False, 0.0
            if raw in (None, "", 0, "0"):
                return True, 0.0
            try:
                val = float(raw)
                if not math.isfinite(val) or val < 0.0:
                    return False, 0.0
                return True, max(0.0, val)
            except (TypeError, ValueError, OverflowError):
                return False, 0.0
        return False, 0.0

    async def _handle_add_memory(self, request: web.Request) -> web.Response:
        body = await request.json()
        scope_key = str(body.get("scope_key") or "").strip()
        content = str(body.get("content") or "").strip()
        pinned = bool(body.get("pinned", False))
        trigger_tags = str(body.get("trigger_tags") or "").strip()
        tier_arg = body.get("tier")
        subject = str(body.get("subject") or "").strip()
        imp_raw = body.get("importance")
        importance: int | None = None
        if imp_raw not in (None, ""):
            try:
                importance = max(1, min(10, int(imp_raw)))
            except (TypeError, ValueError):
                importance = None
        if not scope_key or not content:
            return web.json_response({"ok": False, "error": "scope_key 和 content 不能为空"}, status=400)
        has_exp, exp_val = self._parse_expires_arg(body)
        explicit_lock = bool(
            body.get("tier_locked")
            if "tier_locked" in body
            else (pinned or str(tier_arg or "").strip().lower() in ("mythos", "sonnet", "1", "3"))
        )
        mid = self.hub.store.add_memory(
            scope_key,
            content,
            source="manual",
            category="webui_note",
            pinned=pinned,
            trigger_tags=trigger_tags,
            tier=tier_arg,
            importance=importance,
            subject=subject,
            tier_locked=explicit_lock,
            expires_at=exp_val if has_exp else 0.0,
        )
        if mid is not None:
            self._invalidate_status_cache()
            self.hub.schedule_vector_sync(delay_sec=0.5)
        return web.json_response({"ok": True, "id": mid})

    async def _handle_similar_memories(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        content = str((body or {}).get("content") or "").strip()
        exclude_raw = (body or {}).get("exclude_id")
        exclude_id = int(exclude_raw) if isinstance(exclude_raw, int) and not isinstance(exclude_raw, bool) else None
        if not scope_key or not content:
            return web.json_response({"ok": True, "items": []})
        items = await self.hub.find_similar_memories(scope_key, content, exclude_id=exclude_id, limit=5)
        return web.json_response({"ok": True, "items": items})

    async def _handle_memory_history(self, request: web.Request) -> web.Response:
        mid = int(request.match_info["mid"])
        scope_key = request.query.get("scope", "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope 参数"}, status=400)
        chain = self.hub.store.get_memory_history(scope_key, mid, limit=12)
        return web.json_response({"ok": True, "items": [_memory_to_dict(m) for m in chain]})

    async def _handle_restore_memory(self, request: web.Request) -> web.Response:
        mid = int(request.match_info["mid"])
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or request.query.get("scope", "") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        raw_sup = (body or {}).get("supersede_active_id")
        sup_id = int(raw_sup) if isinstance(raw_sup, int) and not isinstance(raw_sup, bool) and raw_sup > 0 else None
        rec = self.hub.store.restore_memory(scope_key, mid, clear_expiry=True, supersede_active_id=sup_id)
        if rec is None:
            return web.json_response({"ok": False, "error": "未找到可恢复的历史记忆"}, status=404)
        self.hub._prompt_scopes.pop(scope_key, None)
        self._invalidate_status_cache()
        self.hub.schedule_vector_sync(delay_sec=0.5)
        return web.json_response({"ok": True, "item": _memory_to_dict(rec)})

    async def _handle_update_memory(self, request: web.Request) -> web.Response:
        mid = int(request.match_info["mid"])
        body = await request.json()
        scope_key = str(body.get("scope_key") or "").strip()
        has_content = "content" in body and str(body.get("content") or "").strip() != ""
        has_pinned = "pinned" in body
        has_tags = "trigger_tags" in body
        has_tier = "tier" in body and body.get("tier") not in (None, "")
        has_importance = "importance" in body and body.get("importance") not in (None, "")
        has_subject = "subject" in body
        has_pending = "pending_mythos" in body
        has_exp, exp_val = self._parse_expires_arg(body)
        if not scope_key or not (
            has_content or has_pinned or has_tags or has_tier or has_importance or has_subject or has_pending or has_exp
        ):
            return web.json_response({"ok": False, "error": "scope_key 和更新字段不能为空"}, status=400)

        pinned_arg = bool(body["pinned"]) if has_pinned else None
        tags_arg = str(body["trigger_tags"] or "").strip() if has_tags else None
        tier_arg = body["tier"] if has_tier else None
        imp_arg: int | None = None
        if has_importance:
            try:
                imp_arg = max(1, min(10, int(body["importance"])))
            except (TypeError, ValueError):
                imp_arg = None
        subject_arg = str(body["subject"] or "").strip() if has_subject else None
        pending_arg = bool(body["pending_mythos"]) if has_pending else None
        exp_arg = exp_val if has_exp else None
        has_locked = "tier_locked" in body
        if has_locked:
            locked_arg: bool | None = bool(body["tier_locked"])
        elif has_tier or has_pinned or has_importance or has_pending:
            locked_arg = True
        else:
            locked_arg = None

        if not has_content:
            rec = self.hub.store.set_memory_pin(
                scope_key,
                mid,
                pinned=pinned_arg,
                trigger_tags=tags_arg,
                tier=tier_arg,
                importance=imp_arg,
                subject=subject_arg,
                pending_mythos=pending_arg,
                tier_locked=locked_arg,
                expires_at=exp_arg,
            )
            if rec is not None and (has_tags or has_subject):
                self.hub.schedule_vector_sync(delay_sec=0.5)
            return web.json_response(
                {
                    "ok": rec is not None,
                    "id": rec.id if rec else None,
                    "pinned": rec.pinned if rec else False,
                    "tier": rec.tier if rec else None,
                    "tier_name": rec.tier_name if rec else None,
                    "importance": rec.importance if rec else None,
                    "subject": rec.subject if rec else "",
                    "pending_mythos": rec.pending_mythos if rec else False,
                    "tier_locked": rec.tier_locked if rec else False,
                    "expires_at": rec.expires_at if rec else 0.0,
                }
            )
        content = str(body.get("content") or "").strip()
        new_id = self.hub.store.update_memory(
            scope_key,
            mid,
            content,
            source="manual",
            pinned=pinned_arg,
            trigger_tags=tags_arg,
            tier=tier_arg,
            importance=imp_arg,
            subject=subject_arg,
            pending_mythos=pending_arg,
            tier_locked=locked_arg,
            expires_at=exp_arg,
        )
        if new_id is not None:
            self.hub._prompt_scopes.pop(scope_key, None)
            self._invalidate_status_cache()
            self.hub.schedule_vector_sync(delay_sec=0.5)
        return web.json_response({"ok": new_id is not None, "id": new_id})

    async def _handle_delete_memory(self, request: web.Request) -> web.Response:
        mid = int(request.match_info["mid"])
        scope_key = request.query.get("scope", "").strip()
        ok = self.hub.store.archive_memory(scope_key, mid)
        if ok:
            self.hub._prompt_scopes.pop(scope_key, None)
            self._invalidate_status_cache()
        return web.json_response({"ok": ok})

    async def _handle_export_memories(self, request: web.Request) -> web.StreamResponse:
        fmt = (request.query.get("format") or "json").strip().lower()
        scope_key = (request.query.get("scope") or "").strip()
        include_turns = (request.query.get("include_turns") or "0").strip().lower() in ("1", "true", "yes")
        include_inactive = (request.query.get("include_inactive") or "1").strip().lower() in ("1", "true", "yes")
        ts_tag = self.hub.get_user_now()[0].strftime("%Y%m%d_%H%M%S")
        scope_slug = "all" if not scope_key or scope_key.lower() == "all" else "scope"

        if fmt == "sqlite":
            if scope_slug != "all":
                return web.json_response({"ok": False, "error": "SQLite 是全库备份，请选择全部会话"}, status=400)
            with TemporaryDirectory(prefix="dafeiyu-db-bak-") as tmp:
                dst = Path(tmp) / f"dafeiyu_lite_{ts_tag}.sqlite3"
                try:
                    async with self._backup_lock:
                        size = await asyncio.to_thread(self.hub.create_sqlite_backup_file, dst)
                except TimeoutError as err:
                    return web.json_response({"ok": False, "error": str(err)}, status=503)
                stream = web.StreamResponse(headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Disposition": f'attachment; filename="{dst.name}"',
                    "Cache-Control": "no-store", "Content-Length": str(size),
                })
                await stream.prepare(request)
                with dst.open("rb") as fh:
                    while chunk := await asyncio.to_thread(fh.read, 128 * 1024):
                        await stream.write(chunk)
                await stream.write_eof()
                return stream

        try:
            async with self._backup_lock:
                bundle = await asyncio.to_thread(
                    self.hub.export_memories_data, scope_key=scope_key,
                    include_inactive=include_inactive, include_turns=include_turns,
                )
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        if fmt in ("md", "markdown"):
            md_text = self.hub.render_memories_markdown(bundle)
            return web.Response(
                body=md_text.encode("utf-8"),
                content_type="text/markdown",
                charset="utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="dafeiyu_memories_{scope_slug}_{ts_tag}.md"',
                    "Cache-Control": "no-store",
                },
            )
        if fmt != "json":
            return web.json_response({"ok": False, "error": f"不支持的导出格式：{fmt}"}, status=400)
        raw_json = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw_json) > MAX_UPLOAD_BYTES:
            return web.json_response({"ok": False, "error": "JSON 超过 12 MiB，请按会话导出或创建压缩快照"}, status=400)
        return web.Response(
            body=raw_json,
            content_type="application/json",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="dafeiyu_memories_{scope_slug}_{ts_tag}.json"',
                "Cache-Control": "no-store",
            },
        )

    async def _handle_list_memory_backups(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.hub.get_memory_backups_status()})

    async def _handle_create_memory_backup(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        include_turns = bool((body or {}).get("include_turns", False))
        try:
            async with self._backup_lock:
                snap = await asyncio.to_thread(self.hub.create_memory_snapshot, kind="manual",
                                               scope_key=scope_key, include_turns=include_turns)
            return web.json_response({"ok": True, "snapshot": snap, **self.hub.get_memory_backups_status()})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_memory_backup_settings(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        try:
            st = self.hub.update_memory_backup_settings(body or {})
            return web.json_response({"ok": True, **st})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_download_memory_backup(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        try:
            path = self.hub.memory_backup.safe_path(name)
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        if not path.is_file():
            raise web.HTTPNotFound(text="备份快照不存在")
        return web.FileResponse(
            path,
            headers={
                "Content-Disposition": f'attachment; filename="{path.name}"',
                "Cache-Control": "no-store",
            },
        )

    async def _handle_restore_memory_backup(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        body = await request.json() if request.can_read_body else {}
        mode = str((body or {}).get("mode") or "merge").strip().lower()
        target_scope = str((body or {}).get("target_scope") or "").strip()
        restore_turns = (body or {}).get("restore_turns", False)
        if type(restore_turns) is not bool:
            return web.json_response({"ok": False, "error": "恢复历史开关无效"}, status=400)
        try:
            async with self._backup_lock:
                res = await self.hub.restore_memories(
                    name,
                    mode=mode, target_scope=target_scope, restore_turns=restore_turns,
                )
            self._invalidate_status_cache()
            return web.json_response({"ok": True, "result": res, **self.hub.get_memory_backups_status()})
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_delete_memory_backup(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        try:
            ok = self.hub.memory_backup.delete_snapshot(name)
            return web.json_response({"ok": ok, **self.hub.get_memory_backups_status()})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_import_memories(self, request: web.Request) -> web.Response:
        ctype = (request.headers.get("Content-Type") or "").lower()
        raw_bytes = b""
        mode = "merge"
        target_scope = ""
        restore_turns = False

        if "multipart/" in ctype:
            reader = await request.multipart()
            total = 0
            fields = {}
            async for part in reader:
                if part.name not in {"file", "mode", "target_scope", "restore_turns"} or part.name in fields:
                    return web.json_response({"ok": False, "error": "请上传唯一的记忆文件"}, status=400)
                value = bytearray()
                while chunk := await part.read_chunk(64 * 1024):
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES or (part.name != "file" and len(value) + len(chunk) > 512):
                        return web.json_response({"ok": False, "error": "上传文件不可超过 12 MiB，字段不可超过 512 字节"}, status=413)
                    value.extend(chunk)
                fields[part.name] = value
            raw_bytes = bytes(fields.pop("file", b""))
            try:
                fields = {k: v.decode("utf-8").strip() for k, v in fields.items()}
            except UnicodeError:
                return web.json_response({"ok": False, "error": "上传选项格式错误"}, status=400)
            mode = fields.get("mode", "merge").lower()
            target_scope = fields.get("target_scope", "")
            restore_turns = fields.get("restore_turns", "").lower() in ("1", "true", "yes")
        else:
            raw_bytes = await request.read()
            mode = (request.query.get("mode") or "merge").strip().lower()
            target_scope = (request.query.get("target_scope") or "").strip()
            restore_turns = (request.query.get("restore_turns") or "0").strip().lower() in ("1", "true", "yes")

        try:
            async with self._backup_lock:
                res = await self.hub.restore_memories(
                    raw_bytes,
                    mode=mode, target_scope=target_scope, restore_turns=restore_turns,
                )
            self._invalidate_status_cache()
            return web.json_response({"ok": True, "result": res, **self.hub.get_memory_backups_status()})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_get_memory_lifecycle(self, request: web.Request) -> web.Response:
        scope_key = request.query.get("scope", "").strip()
        if not scope_key:
            scopes = self.hub.console_scopes()
            scope_key = scopes[0]["scope_key"] if scopes else "group:default"
        return web.json_response(self.hub.get_memory_lifecycle_status(scope_key))

    async def _handle_compact_memory(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        try:
            res = await self.hub.trigger_scope_compaction(scope_key)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_consolidate_memory(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        try:
            res = await self.hub.trigger_scope_consolidation(scope_key)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_reconcile_memory(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        try:
            res = await self.hub.trigger_scope_reconcile(scope_key)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_distill_entity_dossiers(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        try:
            res = await self.hub.trigger_scope_dossier_distill(scope_key)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_backfill_memory_graph(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        try:
            res = await asyncio.to_thread(self.hub.trigger_memory_graph_backfill, scope_key)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_classify_memory_tiers(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        try:
            res = await self.hub.trigger_scope_tier_classification(scope_key)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_revert_consolidation(self, request: web.Request) -> web.Response:
        log_id = int(request.match_info["log_id"])
        body = await request.json() if request.can_read_body else {}
        scope_key = str((body or {}).get("scope_key") or request.query.get("scope", "") or "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope_key"}, status=400)
        res = self.hub.revert_consolidation(scope_key, log_id)
        return web.json_response(res, status=200 if res.get("ok") else 404)

    async def _handle_list_turns(self, request: web.Request) -> web.Response:
        scope_key = request.query.get("scope", "").strip()
        if not scope_key:
            return web.json_response({"items": [], "total_count": 0, "preview_limit": 35, "context_max_turns": self.hub.config.max_turns})
        raw_limit = request.query.get("limit", "").strip()
        try:
            limit = max(1, min(100, int(raw_limit))) if raw_limit else 35
        except ValueError:
            limit = 35
        turns = self.hub.store.recent_turns(scope_key, limit=limit)
        total_count = self.hub.store.count_turns(scope_key)
        smap = self.hub.store.sticker_file_map()
        ref_map = self.hub.store.resolve_refs_batch(scope_key, [t.reply_to_msg_id for t in turns if t.reply_to_msg_id])
        media_dir = self.hub.config.turn_media_dir
        return web.json_response(
            {
                "items": [_turn_to_dict(t, sticker_map=smap, media_dir=media_dir, ref_map=ref_map) for t in turns],
                "total_count": total_count,
                "preview_limit": limit,
                "context_max_turns": self.hub.config.max_turns,
            }
        )

    async def _handle_turns_history(self, request: web.Request) -> web.Response:
        scope_key = request.query.get("scope", "").strip()
        if not scope_key:
            return web.json_response(
                {
                    "scope_key": "",
                    "total_count": 0,
                    "filtered_count": 0,
                    "image_turn_count": 0,
                    "sticker_turn_count": 0,
                    "has_more": False,
                    "next_before_id": None,
                    "context_max_turns": self.hub.config.max_turns,
                    "items": [],
                }
            )
        q = request.query.get("q", "").strip()
        media = request.query.get("media", "all").strip()
        if media not in ("all", "any", "user_image", "sticker"):
            media = "all"
        raw_before = request.query.get("before_id", "").strip()
        before_id: int | None = None
        if raw_before:
            try:
                parsed = int(raw_before)
                if parsed > 0:
                    before_id = parsed
            except ValueError:
                before_id = None
        raw_limit = request.query.get("limit", "").strip()
        try:
            limit = max(1, min(100, int(raw_limit))) if raw_limit else 50
        except ValueError:
            limit = 50
        res = self.hub.store.query_turns_history(
            scope_key,
            q=q,
            media=media,
            before_id=before_id,
            limit=limit,
        )
        smap = self.hub.store.sticker_file_map()
        ref_map = self.hub.store.resolve_refs_batch(
            scope_key, [t.reply_to_msg_id for t in res["items"] if t.reply_to_msg_id]
        )
        media_dir = self.hub.config.turn_media_dir
        return web.json_response(
            {
                "scope_key": scope_key,
                "total_count": res["total_count"],
                "filtered_count": res["filtered_count"],
                "image_turn_count": res["image_turn_count"],
                "sticker_turn_count": res["sticker_turn_count"],
                "has_more": res["has_more"],
                "next_before_id": res["next_before_id"],
                "context_max_turns": self.hub.config.max_turns,
                "items": [_turn_to_dict(t, sticker_map=smap, media_dir=media_dir, ref_map=ref_map) for t in res["items"]],
            }
        )

    async def _handle_turn_media_file(self, request: web.Request) -> web.StreamResponse:
        raw_name = request.match_info["file_name"]
        clean_name = Path(raw_name).name
        if clean_name != raw_name or Path(clean_name).suffix.lower() not in ALLOWED_STICKER_EXTS:
            raise web.HTTPBadRequest(text="非法历史图片文件名")
        path = self.hub.config.turn_media_dir / clean_name
        if not path.is_file():
            raise web.HTTPNotFound(text="历史图片不存在或已清理")
        return web.FileResponse(path, headers={"Cache-Control": "private, max-age=604800"})

    async def _handle_clear_turns(self, request: web.Request) -> web.Response:
        scope_key = request.query.get("scope", "").strip()
        if not scope_key:
            return web.json_response({"ok": False, "error": "缺少 scope"}, status=400)
        candidate_files = self.hub.store.list_scope_media_files(scope_key)
        deleted = self.hub.store.clear_turns(scope_key)
        if candidate_files:
            still_used = self.hub.store.all_referenced_media_files()
            media_dir = self.hub.config.turn_media_dir
            for fname in candidate_files:
                if fname in still_used:
                    continue
                target = media_dir / fname
                if target.is_file():
                    try:
                        target.unlink()
                    except OSError:
                        pass
        await self.hub.reset_sessions(scope_key)
        self._invalidate_status_cache()
        return web.json_response({"ok": True, "deleted": deleted})

    async def _handle_get_guardrails(self, _request: web.Request) -> web.Response:
        return web.json_response(self.hub.get_guardrails())

    async def _handle_save_guardrails(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            updated = self.hub.update_guardrails(body)
            self._invalidate_status_cache()
            return web.json_response({"ok": True, "guardrails": updated})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_list_special_days(self, request: web.Request) -> web.Response:
        scope_key = request.query.get("scope", "").strip()
        return web.json_response(self.hub.get_special_days_snapshot(scope_key=scope_key))

    async def _handle_add_special_day(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            year_raw = body.get("year")
            year_val = int(year_raw) if year_raw not in (None, "") else None
            sd_id = self.hub.store.upsert_special_day(
                name=str(body.get("name") or ""),
                calendar=str(body.get("calendar") or "solar"),
                month=int(body.get("month") or 0),
                day=int(body.get("day") or 0),
                scope_key=str(body.get("scope_key") or ""),
                year=year_val,
                greeting_hint=str(body.get("greeting_hint") or ""),
                note=str(body.get("note") or ""),
                source="manual",
                enabled=bool(body.get("enabled", True)),
            )
            self._invalidate_status_cache()
            return web.json_response({"ok": True, "id": sd_id, "snapshot": self.hub.get_special_days_snapshot()})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_delete_special_day(self, request: web.Request) -> web.Response:
        sd_id = int(request.match_info["sd_id"])
        ok = self.hub.store.delete_special_day(sd_id)
        if ok:
            self._invalidate_status_cache()
        return web.json_response({"ok": ok, "snapshot": self.hub.get_special_days_snapshot()})

    async def _handle_sync_special_days(self, _request: web.Request) -> web.Response:
        added = self.hub.store.sync_special_days_from_memories()
        if added:
            self._invalidate_status_cache()
        return web.json_response({"ok": True, "added": added, "snapshot": self.hub.get_special_days_snapshot()})

    async def _handle_get_vectors_status(self, _request: web.Request) -> web.Response:
        return web.json_response(self.hub.get_vector_status())

    async def _handle_rebuild_vectors(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        force = bool((body or {}).get("force", False))
        try:
            result = await self.hub.sync_vectors_once(
                force=force,
                max_memories=500,
                max_episodes=500,
                max_stickers=200,
            )
            self._invalidate_status_cache()
            return web.json_response({"ok": True, **result})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    # ==================== Code-RSI 递归自我改进控制台 API ====================

    async def _handle_rsi_status(self, _request: web.Request) -> web.Response:
        return web.json_response(self.rsi_service.get_status())

    async def _handle_rsi_settings(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求体必须是合法 JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是对象"}, status=400)
        try:
            updated = self.rsi_service.save_settings(body)
            return web.json_response({"ok": True, "settings": updated, "status": self.rsi_service.get_status()})
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_rsi_proposals_generate(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求体必须是合法 JSON"}, status=400)
        max_props = body.get("max_proposals", 3) if isinstance(body, dict) else None
        if type(max_props) is not int or not 1 <= max_props <= 3:
            return web.json_response({"ok": False, "error": "提案数须为 1 到 3 的整数"}, status=400)
        try:
            res = self.rsi_service.start_limited_proposal_cycle(source="manual", max_proposals=max_props)
            return web.json_response({**res, "status": self.rsi_service.get_status(use_cache=False)})
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_rsi_proposal_diff(self, request: web.Request) -> web.Response:
        pid = request.match_info.get("pid", "")
        try:
            return web.json_response(self.rsi_service.get_proposal_diff(pid))
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_rsi_proposal_regenerate(self, request: web.Request) -> web.Response:
        pid = request.match_info.get("pid", "")
        try:
            res = self.rsi_service.start_regenerate_proposal(pid)
            return web.json_response({**res, "status": self.rsi_service.get_status(use_cache=False)})
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_rsi_proposal_approve(self, request: web.Request) -> web.Response:
        pid = request.match_info.get("pid", "")
        try:
            preview = request.path.endswith("/test")
            res = await self.rsi_service.review_proposal(
                pid, preview=preview, verification_id=request.headers.get("X-RSI-Verification", ""),
            )
            return web.json_response(res, status=200 if res["ok"] else 422)
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_rsi_proposal_dismiss(self, request: web.Request) -> web.Response:
        pid = request.match_info.get("pid", "")
        try:
            res = self.rsi_service.dismiss_proposal(pid)
            return web.json_response(res)
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_rsi_proposal_rollback(self, request: web.Request) -> web.Response:
        pid = request.match_info.get("pid", "")
        try:
            res = await self.rsi_service.rollback_deployed_proposal(pid)
            return web.json_response(res)
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_rsi_feedback_add(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求体必须是合法 JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是对象"}, status=400)
        try:
            res = self.rsi_service.add_manual_feedback(
                text=str(body.get("text") or ""),
                category=str(body.get("category") or "improvement"),
            )
            return web.json_response(res)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_rsi_feedback_ignore(self, request: web.Request) -> web.Response:
        fid = request.match_info.get("fid", "")
        try:
            res = self.rsi_service.ignore_feedback(fid)
            return web.json_response(res)
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_rsi_scan(self, _request: web.Request) -> web.Response:
        try:
            res = await self.rsi_service.trigger_scan()
            return web.json_response(res)
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_rsi_run(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是对象"}, status=400)
        ticket_id = str(body.get("ticket_id") or "").strip()
        if not ticket_id:
            return web.json_response({"ok": False, "error": "请选择要运行的实验任务单"}, status=400)
        try:
            res = self.rsi_service.start_live_run(
                ticket_id=ticket_id,
                model_id=str(body.get("model_id") or ""),
                policy_id=str(body.get("policy_id") or ""),
                max_rounds=body.get("max_rounds"),
                save_local_branch=body.get("save_local_branch"),
            )
            return web.json_response({**res, "status": self.rsi_service.get_status()})
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_rsi_candidate_diff(self, request: web.Request) -> web.Response:
        cid = request.match_info.get("cid", "")
        try:
            diff_text = self.rsi_service.get_candidate_diff(cid)
            return web.json_response({"ok": True, "candidate_id": cid, "diff": diff_text})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except FileNotFoundError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)

    async def _handle_rsi_candidate_delete(self, request: web.Request) -> web.Response:
        cid = request.match_info.get("cid", "")
        try:
            removed = self.rsi_service.delete_candidate(cid)
            if not removed:
                return web.json_response({"ok": False, "error": "候选补丁不存在"}, status=404)
            return web.json_response({"ok": True, "status": self.rsi_service.get_status()})
        except PatrolLockError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_get_changelog(self, _request: web.Request) -> web.StreamResponse:
        path = ASSETS_DIR / "changelog.json"
        if not path.is_file():
            raise web.HTTPNotFound(text="更新记录不存在")
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def _handle_list_integrations(self, _request: web.Request) -> web.Response:
        return web.json_response(self.hub.integrations.list_summary())

    async def _handle_integrations_catalog(self, request: web.Request) -> web.Response:
        force_remote = request.query.get("refresh", "").strip().lower() in ("1", "true", "yes")
        try:
            data = await self.hub.integrations.fetch_catalog(force_remote=force_remote)
            return web.json_response(data)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=502)

    async def _handle_install_integration_plugin(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是 JSON 对象"}, status=400)
        plugin_id = str(body.get("plugin_id") or "").strip()
        url = str(body.get("url") or "").strip()
        try:
            if plugin_id:
                res = await self.hub.integrations.install_catalog_plugin(
                    plugin_id, expected_version=str(body.get("expected_version") or "").strip(),
                )
            elif url:
                res = await self.hub.integrations.install_url_plugin(url)
            else:
                return web.json_response({"ok": False, "error": "请提供 plugin_id 或 url"}, status=400)
            return web.json_response({"ok": True, **res})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_upload_integration_plugin(self, request: web.Request) -> web.Response:
        if "multipart/form-data" not in request.headers.get("Content-Type", ""):
            return web.json_response({"ok": False, "error": "请通过 multipart/form-data 上传 .zip 插件包"}, status=400)
        max_bytes = 2 * 1024 * 1024
        file_bytes = b""
        file_name = ""
        reader = await request.multipart()
        async for part in reader:
            if part.name == "file":
                file_name = (part.filename or "").strip()
                buf = bytearray()
                while True:
                    chunk = await part.read_chunk(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return web.json_response({"ok": False, "error": "插件压缩包超过 2 MiB 上限"}, status=400)
                file_bytes = bytes(buf)
                break
        if not file_bytes:
            return web.json_response({"ok": False, "error": "未收到插件压缩包文件"}, status=400)
        if file_name and not file_name.lower().endswith(".zip"):
            return web.json_response({"ok": False, "error": "仅支持上传 .zip 格式插件包"}, status=400)
        try:
            res = await self.hub.integrations.install_zip_plugin(file_bytes, source="upload", source_url=file_name)
            return web.json_response({"ok": True, **res})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_uninstall_integration_plugin(self, request: web.Request) -> web.Response:
        plugin_id = request.match_info["plugin_id"].strip()
        try:
            res = await self.hub.integrations.uninstall_plugin(plugin_id)
            return web.json_response({"ok": True, **res})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_update_integration(self, request: web.Request) -> web.Response:
        service_id = request.match_info["service_id"].strip()
        body = await request.json() if request.can_read_body else {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是 JSON 对象"}, status=400)
        cfg_updates = body.get("config") if isinstance(body.get("config"), dict) else {}
        sec_updates = body.get("secrets") if isinstance(body.get("secrets"), dict) else None
        try:
            item = self.hub.integrations.update_service(
                service_id,
                config_updates=cfg_updates,
                secret_updates=sec_updates,
            )
            if item.get("enabled"):
                try:
                    await self.hub.integrations.refresh_ambient_caches()
                    item = self.hub.integrations.get_service_summary(service_id)
                except Exception:
                    pass
            return web.json_response({"ok": True, "item": item, "summary": self.hub.integrations.list_summary()})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_test_integration(self, request: web.Request) -> web.Response:
        service_id = request.match_info["service_id"].strip()
        try:
            res = await self.hub.integrations.test_service(service_id)
            return web.json_response(res)
        except ValueError as err:
            return web.json_response({"ok": False, "detail": str(err)}, status=404)
        except Exception as err:
            return web.json_response({"ok": False, "detail": str(err)}, status=500)

    async def _handle_integration_public_data(self, request: web.Request) -> web.Response:
        service_id = request.match_info["service_id"].strip()
        data_key = request.match_info["data_key"].strip()
        try:
            data = self.hub.integrations.get_service_public_data(service_id, data_key)
            return web.json_response(data, headers={"Cache-Control": "public, max-age=86400"})
        except (ValueError, KeyError) as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)

    async def _handle_integration_oauth(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("callback", ""), str):
                raise ValueError("授权请求格式无效")
            result = await self.hub.integrations.oauth(request.match_info["service_id"], body.get("callback"))
            return web.json_response({"ok": True, **result}, headers={"Cache-Control": "no-store"})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_integration_qr_start(self, request: web.Request) -> web.Response:
        service_id = request.match_info["service_id"].strip()
        try:
            res = await self.hub.integrations.start_qr_login(service_id)
            return web.json_response({"ok": True, **res})
        except (ValueError, NotImplementedError) as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_integration_qr_poll(self, request: web.Request) -> web.Response:
        service_id = request.match_info["service_id"].strip()
        body = await request.json() if request.can_read_body else {}
        qr_key = str((body or {}).get("qr_key") or "").strip() if isinstance(body, dict) else ""
        try:
            res = await self.hub.integrations.poll_qr_login(service_id, qr_key)
            return web.json_response({"ok": True, **res})
        except (ValueError, NotImplementedError) as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    async def _handle_clear_integration_secrets(self, request: web.Request) -> web.Response:
        service_id = request.match_info["service_id"].strip()
        try:
            item = self.hub.integrations.clear_service_secrets(service_id)
            return web.json_response({"ok": True, "item": item, "summary": self.hub.integrations.list_summary()})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=404)

    def _watch_tasks_payload(self, **extra: Any) -> dict[str, Any]:
        return {
            "ok": True,
            **self.hub.watch_hub.snapshot(limit_events=24),
            "qq_push_authorized": qq_push_authorized(),
            "proactive_watch_enabled": bool(self.hub.config.proactive_watch_enabled),
            **extra,
        }

    async def _handle_list_watch_tasks(self, _request: web.Request) -> web.Response:
        return web.json_response(self._watch_tasks_payload())

    async def _handle_watch_tasks_settings(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "参数无效"}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("proactive_watch_enabled"), bool):
            return web.json_response({"ok": False, "error": "参数无效"}, status=400)
        enabled = body["proactive_watch_enabled"]
        if enabled and not qq_push_authorized():
            return web.json_response({"ok": False, "error": "当前部署未开启 QQ 主动消息权限"}, status=400)
        self.hub.config.proactive_watch_enabled = enabled
        self.hub.config.save_persisted_settings()
        return web.json_response(self._watch_tasks_payload())

    async def _handle_toggle_watch_task(self, request: web.Request) -> web.Response:
        try:
            tid = int(request.match_info["task_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的任务 ID"}, status=400)
        task = self.hub.watch_hub.get_task(tid)
        if task is None:
            return web.json_response({"ok": False, "error": "任务不存在"}, status=404)
        next_status = "paused" if task.get("status") == "active" else "active"
        updated = self.hub.watch_hub.set_task_status(tid, next_status)
        return web.json_response(self._watch_tasks_payload(task=updated))

    async def _handle_poll_watch_task(self, request: web.Request) -> web.Response:
        try:
            tid = int(request.match_info["task_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的任务 ID"}, status=400)
        task = self.hub.watch_hub.get_task(tid)
        if task is None:
            return web.json_response({"ok": False, "error": "任务不存在"}, status=404)
        res = await self.hub.watch_hub.poll_due_tasks(self.hub.integrations, force_task_id=tid)
        return web.json_response(self._watch_tasks_payload(poll=res))

    async def _handle_delete_watch_task(self, request: web.Request) -> web.Response:
        try:
            tid = int(request.match_info["task_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的任务 ID"}, status=400)
        if not self.hub.watch_hub.delete_task(tid):
            return web.json_response({"ok": False, "error": "任务不存在"}, status=404)
        return web.json_response(self._watch_tasks_payload())

    async def _handle_mark_watch_events_read(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "请求内容无效"}, status=400)
        if body == {}:
            # 保留控制台原有的全部已读请求。显式空列表只表示没有选中动态。
            marked = self.hub.store.dismiss_all_watch_events()
        else:
            ids = body.get("event_ids") if isinstance(body, dict) else None
            if not isinstance(ids, list) or len(ids) > 500 or any(
                type(i) not in (str, int) or not re.fullmatch(r"[0-9]{1,19}", str(i))
                or not 0 < int(i) < 2**63 for i in ids
            ):
                return web.json_response({"ok": False, "error": "无效的动态编号列表"}, status=400)
            marked = self.hub.watch_hub.mark_delivered([int(i) for i in ids], via="dismissed")
        return web.json_response(self._watch_tasks_payload(marked=marked))

    async def _handle_updater_health(self, request: web.Request) -> web.Response:
        if request.remote != "127.0.0.1" or request.headers.get("X-Dafeiyu-Public"):
            raise web.HTTPNotFound()
        return web.json_response({"version": __version__, "boot": self.hub.self_updater.boot_id},
                                 headers={"Cache-Control": "no-store"})

    async def _handle_self_updater_status(self, _request: web.Request) -> web.Response:
        return web.json_response(self.hub.get_self_updater_status(), headers={"Cache-Control": "no-store"})

    async def _handle_self_updater_settings(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(self.hub.save_updater_settings(await request.json()))
        except (ValueError, SelfUpdateError) as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_self_updater_check(self, _request: web.Request) -> web.Response:
        res = await self.hub.check_self_updates()
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_self_updater_reset_staging(self, _request: web.Request) -> web.Response:
        res = await self.hub.reset_self_updater_staging()
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_self_updater_run(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if (not isinstance(body, dict) or type(body.get("apply_deploy")) is not bool
                or not isinstance(body.get("expected_sha"), str) or not body["expected_sha"]):
            return web.json_response({"ok": False, "error": "请明确确认操作及目标提交"}, status=400)
        prefer_upstream = body.get("prefer_upstream_on_conflict", False)
        if type(prefer_upstream) is not bool:
            return web.json_response({"ok": False, "error": "冲突处理参数无效"}, status=400)
        push_to_github = body.get("push_to_github", False)
        if type(push_to_github) is not bool:
            return web.json_response({"ok": False, "error": "推送参数无效"}, status=400)
        sync_remote_to_local = body.get("sync_remote_to_local", False)
        if type(sync_remote_to_local) is not bool:
            return web.json_response({"ok": False, "error": "本地优先同步参数无效"}, status=400)
        conflict_strategy = body.get("conflict_strategy", "abort")
        if not isinstance(conflict_strategy, str) or conflict_strategy not in ("abort", "ai_merge", "prefer_upstream", "prefer_local"):
            return web.json_response({"ok": False, "error": "冲突处理策略无效"}, status=400)
        if sync_remote_to_local and (prefer_upstream or conflict_strategy == "prefer_upstream"):
            return web.json_response({"ok": False, "error": "不能同时选择远端优先与本地优先"}, status=400)
        if conflict_strategy == "prefer_local" and not (push_to_github or sync_remote_to_local):
            return web.json_response({"ok": False, "error": "本地优先策略必须配合同步推送至远端使用"}, status=400)
        res = self.hub.trigger_self_update(
            apply_deploy=body["apply_deploy"],
            expected_sha=body["expected_sha"],
            prefer_upstream_on_conflict=prefer_upstream,
            conflict_strategy=conflict_strategy,
            push_to_github=push_to_github,
            sync_remote_to_local=sync_remote_to_local,
        )
        return web.json_response(res, status=200 if res.get("ok") else 409)

    async def _handle_self_updater_rollback(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("backup"), str) or not body["backup"].strip():
            return web.json_response({"ok": False, "error": "请选择备份"}, status=400)
        res = await self.hub.rollback_self_update(backup_name=body["backup"])
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_update_now_playing(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是 JSON 对象"}, status=400)
        allow_group = body.get("allow_in_group") if "allow_in_group" in body else None
        np = self.hub.integrations.update_now_playing(
            title=str(body.get("title") or ""),
            artist=str(body.get("artist") or ""),
            album=str(body.get("album") or ""),
            source_app=str(body.get("source_app") or ""),
            playing=bool(body.get("playing", True)),
            allow_in_group=(bool(allow_group) if allow_group is not None else None),
        )
        return web.json_response({"ok": True, "now_playing": np})

    async def _handle_get_gemini_credentials(self, _request: web.Request) -> web.Response:
        return web.json_response(self.hub.get_gemini_credentials_summary())

    async def _handle_save_gemini_credentials(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            summary = self.hub.update_gemini_credentials(body if isinstance(body, dict) else {})
            return web.json_response({"ok": True, "credentials": summary})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_test_gemini_credentials(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        provider = str((body or {}).get("provider") or "").strip() or None
        try:
            res = await self.hub.test_gemini_credentials(provider)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "detail": str(err)}, status=400)

    async def _handle_clear_gemini_credentials(self, request: web.Request) -> web.Response:
        provider = request.query.get("provider", "").strip()
        try:
            summary = self.hub.clear_gemini_credentials(provider)
            return web.json_response({"ok": True, "credentials": summary})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_reminders(self, _request: web.Request) -> web.Response:
        result = await asyncio.to_thread(
            self.hub.reminders.snapshot, self.hub.get_user_now()[0], ready=self.hub.qq_ready,
        )
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def _handle_update_reminders(self, request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            return web.json_response({"error": "需要 JSON 请求。"}, status=415)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请检查提醒参数。")
            message = await asyncio.to_thread(self.hub.reminders.change, body, self.hub.get_user_now()[0])
        except (json.JSONDecodeError, UnicodeError):
            return web.json_response({"error": "提醒请求格式不正确。"}, status=400)
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        return web.json_response({"ok": True, "message": message}, headers={"Cache-Control": "no-store"})

    async def _handle_notebook(self, request: web.Request) -> web.Response:
        # 不接收外部作用域参数，始终以当前绑定为准。
        try:
            today = self.hub.get_user_now()[0].date().isoformat()
            result = await asyncio.to_thread(
                self.hub.notebook.snapshot,
                request.query.get("day", ""),
                today=today,
            )
        except ValueError:
            return web.json_response({"error": "请填写有效的日记日期。"}, status=400)
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def _handle_update_notebook(self, request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            return web.json_response({"error": "需要 JSON 请求。"}, status=415)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请检查日记参数。")
            message = self.hub.notebook.change(body)
        except (json.JSONDecodeError, UnicodeError):
            return web.json_response({"error": "日记请求格式不正确。"}, status=400)
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        return web.json_response({"ok": True, "message": message}, headers={"Cache-Control": "no-store"})

    async def _handle_extract_notebook_memories(self, request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            return web.json_response({"error": "需要 JSON 请求。"}, status=415)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请检查提炼参数。")
            revision = str(body.get("revision") or "")
            result = await self.hub.notebook_learner.extract_from_memories_once(self.hub, revision=revision)
        except (json.JSONDecodeError, UnicodeError):
            return web.json_response({"error": "日记请求格式不正确。"}, status=400)
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        except Exception as err:
            logging.getLogger(__name__).warning("一次性记忆提炼失败: %s", type(err).__name__)
            return web.json_response({"error": f"记忆提炼失败（{type(err).__name__}），本次未锁定，可稍后重试。"}, status=503)
        return web.json_response({"ok": True, **result}, headers={"Cache-Control": "no-store"})

    async def _handle_generate_diary_story(self, request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            return web.json_response({"error": "需要 JSON 请求。"}, status=415)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请检查日记参数。")
            day_key = str(body.get("day") or "").strip()
            revision = body.get("revision")
            if revision is not None and not isinstance(revision, str):
                raise ValueError("日记状态参数无效。")
            result = await self.hub.diary_story.generate_day_story(
                self.hub,
                day_key=day_key,
                revision=revision,
                allow_fallback=True,
            )
        except (json.JSONDecodeError, UnicodeError):
            return web.json_response({"error": "日记请求格式不正确。"}, status=400)
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        except Exception as err:
            logging.getLogger(__name__).warning("当日日记生成失败: %s", type(err).__name__)
            return web.json_response({"error": f"当日日记生成失败（{type(err).__name__}），请稍后重试。"}, status=503)
        return web.json_response({"ok": True, **result}, headers={"Cache-Control": "no-store"})

    async def _handle_get_cognition(self, _request: web.Request) -> web.Response:
        return web.json_response(self.hub.get_cognition_snapshot())

    async def _handle_get_cognition_regions(self, _request: web.Request) -> web.Response:
        # 优先复用仓库内置开源全球行政区划数据，即使尚未安装天气拓展也能使用四级联动选择器
        candidates = (
            self.hub.config.extensions_local_dir / "weather" / "regions_data.json",
            self.hub.config.plugins_dir / "weather" / "regions_data.json",
        )
        for p in candidates:
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    return web.json_response(data, headers={"Cache-Control": "public, max-age=86400"})
                except (OSError, json.JSONDecodeError):
                    continue
        return web.json_response(
            {
                "countries": [{"c": "CN", "n": "中国", "g": [35.0, 105.0]}],
                "cn_pca": {"北京市": {"市辖区": ["东城区", "西城区", "海淀区"]}},
            },
            headers={"Cache-Control": "public, max-age=3600"},
        )

    async def _handle_save_cognition_profile(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是 JSON 对象"}, status=400)
        sync_weather = bool(body.get("sync_weather", True))
        try:
            snap = await self.hub.update_cognition_profile(body, sync_weather=sync_weather)
            return web.json_response({"ok": True, "snapshot": snap, "status": self.hub.get_status_snapshot()})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_save_cognition_map_keys(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        try:
            snap = self.hub.update_cognition_map_keys(body if isinstance(body, dict) else {})
            return web.json_response({"ok": True, "snapshot": snap})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_clear_cognition_map_key(self, request: web.Request) -> web.Response:
        provider = request.query.get("provider", "").strip()
        try:
            snap = self.hub.clear_cognition_map_key(provider)
            return web.json_response({"ok": True, "snapshot": snap})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_test_cognition_map_key(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        provider = str((body or {}).get("provider") or "").strip()
        try:
            res = await self.hub.test_cognition_map_provider(provider)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "detail": str(err)}, status=400)

    async def _handle_geocode_owner_address(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        address = str((body or {}).get("address") or "").strip()
        city_hint = str((body or {}).get("city_hint") or "").strip()
        provider = str((body or {}).get("provider") or "").strip()
        region_value = str((body or {}).get("region_value") or "").strip()
        sync_weather = bool((body or {}).get("sync_weather", True))
        try:
            res = await self.hub.geocode_owner_address(
                address,
                city_hint=city_hint,
                provider=provider,
                region_value=region_value,
                sync_weather=sync_weather,
            )
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_test_cognition_nearby(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        keyword = str((body or {}).get("keyword") or "奶茶").strip()
        radius_m = int((body or {}).get("radius_m") or 2000)
        try:
            res = await self.hub.test_cognition_nearby(keyword, radius_m=radius_m)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_refresh_cognition_impression(self, _request: web.Request) -> web.Response:
        try:
            res = await self.hub.refresh_cognition_impression()
            return web.json_response({**res, "status": self.hub.get_status_snapshot()})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception:
            return web.json_response({"ok": False, "error": "手账刷新失败，请稍后重试"}, status=500)

    async def _handle_get_life(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "life": self.hub.get_life_snapshot()})

    async def _handle_life_interact(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("请指定生活互动动作")
            return web.json_response(self.hub.interact_with_life(body.get("action")))
        except InteractionCooldown as err:
            return web.json_response({"ok": False, "error": str(err), "remaining_sec": err.remaining_sec},
                                     status=429, headers={"Retry-After": str(err.remaining_sec)})
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_confirm_meeting(self, request: web.Request) -> web.Response:
        try:
            result = self.hub.confirm_first_meeting(await request.json())
            return web.json_response(result)
        except MeetingConflict as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_confirm_deployed(self, request: web.Request) -> web.Response:
        try:
            result = self.hub.confirm_deployed_date(await request.json())
            return web.json_response(result)
        except MeetingConflict as err:
            return web.json_response({"ok": False, "error": str(err)}, status=409)
        except ValueError as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_life_settings(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            if isinstance(body, dict) and "sharing" in body:
                # 保存互通偏好和进行中的回复串行，避免旧权限的结果在新设置生效后写回。
                async with self.hub.limiter.lock:
                    res = self.hub.update_life_settings(body)
            else:
                res = self.hub.update_life_settings(body)
            return web.json_response(res)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=400)

    async def _handle_sandbox_chat(self, request: web.Request) -> web.Response:
        content_type = request.headers.get("Content-Type", "")
        fields: dict[str, str] = {}
        img_bytes = b""
        img_ext = ""
        if "multipart/form-data" in content_type:
            reader = await request.multipart()
            async for part in reader:
                if part.name == "image":
                    fn = part.filename or ""
                    ext = Path(fn).suffix.lower()
                    if ext in ALLOWED_STICKER_EXTS:
                        img_bytes = await part.read(decode=False)
                        img_ext = ext
                else:
                    fields[part.name] = (await part.text()).strip()
        else:
            raw = await request.json()
            fields = {str(k): str(v) for k, v in raw.items()}

        text = fields.get("text", "").strip() or "看看这张图"
        scope_key = fields.get("scope_key", "sandbox:group") or "sandbox:group"
        scope_type = "private" if scope_key.startswith("private:") else "group"
        is_owner = fields.get("is_owner", "true").lower() in ("1", "true", "yes")
        sender_label = fields.get("sender_label") or (self.hub.get_owner_display_name() if is_owner else "测试群友")
        persist = fields.get("persist", "true").lower() in ("1", "true", "yes")

        try:
            with TemporaryDirectory(prefix="dafeiyu-web-") as tmp:
                images: tuple[Path, ...] = ()
                image_status = "none"
                if img_bytes and img_ext:
                    img_path = Path(tmp) / f"sandbox{img_ext}"
                    img_path.write_bytes(img_bytes)
                    images = (img_path,)
                    image_status = "available:1"

                result = await self.hub.chat_turn(
                    channel="webui_sandbox",
                    scope_key=scope_key,
                    scope_type=scope_type,
                    scope_name="网页试聊沙箱" if scope_key.startswith("sandbox:") else self.hub.get_default_group_name(),
                    sender_id="webui_owner",
                    sender_label=sender_label,
                    is_owner=is_owner,
                    text=text,
                    images=images,
                    image_status=image_status,
                    allow_memory=bool(persist and not images),
                    persist_turns=persist,
                )
            self._invalidate_status_cache()
            return web.json_response({"ok": True, **result})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)


async def _serve_standalone(port: int) -> None:
    cfg = AppConfig()
    cfg.load_persisted_settings()
    cfg.webui_port = port
    hub = RuntimeHub(cfg, load_persisted=False)
    await hub.start(warmup_backend=False)
    server = WebUIServer(hub)
    bound_port = await server.start()
    print(f"dafeiyu-lite standalone WebUI ready: http://{cfg.webui_host}:{bound_port}/", flush=True)
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await server.stop()
        await hub.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="独立启动 dafeiyu-lite 可定制 WebUI")
    parser.add_argument("--port", type=int, default=AppConfig().webui_port)
    args = parser.parse_args()
    asyncio.run(_serve_standalone(args.port))


if __name__ == "__main__":
    main()
