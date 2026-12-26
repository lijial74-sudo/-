"""第三方连接中心总管：核心零预装、插件按需下载热加载、配置/密钥隔离与三级隐私权限门控。"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from .base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    IntegrationHost,
    PERMISSION_OWNER_WRITE,
    PERMISSION_PERSONAL_READ,
)
from .plugins import (
    DEFAULT_CATALOG_URL,
    PluginError,
    PluginStore,
    is_newer_version,
    validate_plugin_id,
)
from .secrets import IntegrationSecretStore

logger = logging.getLogger(__name__)

_URL_PATTERN = re.compile(r"https?://([^\s<>\"'）】\]，。！？]+)", re.IGNORECASE)

_SHORT_SERVICE_NAMES: dict[str, str] = {
    "weather": "天气",
    "wiki_moegirl": "萌娘百科",
    "bilibili": "B站",
    "steam": "Steam",
    "now_playing": "正在播放",
    "owner_maps": "地图",
    "repo_auto_updater": "仓库自更新",
}

_ACTION_LABELS: dict[str, str] = {
    "now_playing": "当前播放",
    "recent_tracks": "最近收听",
    "top_tracks": "常听排行",
    "play": "继续播放",
    "pause": "暂停播放",
    "next": "下一首",
    "previous": "上一首",
    "save_track": "收藏歌曲",
    "add_to_playlist": "加入歌单",
    "lookup_wiki": "查词条",
    "query_city": "查天气",
    "set_city": "改城市",
    "get_video": "查视频",
    "get_popular": "查热门",
    "get_history": "查历史",
    "get_toview": "稍后再看",
    "like_video": "点赞",
    "watch_later": "加稍后再看",
    "search_game": "搜游戏",
    "get_game": "查游戏",
    "get_status": "查在玩",
    "get_recent_games": "近两周游玩",
    "get_library": "查游戏库",
    "get_achievements": "查成就",
    "search_nearby": "查周边",
    "estimate_route": "查路线",
    "check_updates": "查仓库更新",
    "sync_and_deploy": "合并并部署",
    "rollback_last": "回滚备份",
}


def _short_service_name(sid: str, display_name: str = "") -> str:
    if sid in _SHORT_SERVICE_NAMES:
        return _SHORT_SERVICE_NAMES[sid]
    raw = str(display_name or sid).strip()
    for sep in ("（", "(", "&", "·", " "):
        if sep in raw:
            head = raw.split(sep, 1)[0].strip()
            if head:
                raw = head
                break
    return raw[:8] or sid[:8]


def _format_action_label(action: str) -> str:
    clean = str(action or "").strip()
    return _ACTION_LABELS.get(clean, clean[:12] or "调用")


def _summarize_action_params(params: dict[str, Any] | None) -> str:
    if not isinstance(params, dict):
        return ""
    for key in ("query", "keyword", "destination", "city", "bvid", "appid", "url", "title", "name"):
        val = params.get(key)
        if val is None:
            continue
        txt = str(val).strip()
        if not txt:
            continue
        txt = re.sub(r"^https?://", "", txt, flags=re.IGNORECASE)
        return txt[:24]
    return ""


def sanitize_qq_outbound_urls(text: str) -> str:
    """当 QQ 官方接口因包含未加白外链（40034005）拒发时，自动脱敏 URL 协议头并保留可读短提示。"""
    def _repl(match: re.Match[str]) -> str:
        body = match.group(1).rstrip(".,;:!?)")
        # 避免残留域名被腾讯正则再次拦截，将点号替换为中间点
        safe = body.replace(".", "·")
        return f"「{safe[:64]}」"

    return _URL_PATTERN.sub(_repl, text or "")


class IntegrationManager:
    """统一管理按需安装的第三方连接插件、三级权限门控、缓存刷新与通用实时播放状态。"""

    NOW_PLAYING_TTL_SEC = 600.0  # 10 分钟未续报自动过期

    def __init__(
        self,
        config_path: Path,
        secrets_path: Path,
        *,
        plugins_dir: Path | None = None,
        extensions_local_dir: Path | None = None,
        catalog_url: str = DEFAULT_CATALOG_URL,
        host: IntegrationHost | None = None,
        allow_local_urls: bool = False,
    ) -> None:
        self.config_path = Path(config_path)
        self.plugins_dir = Path(plugins_dir) if plugins_dir is not None else (self.config_path.parent / "plugins")
        self.secret_store = IntegrationSecretStore(secrets_path)
        self.host = host or IntegrationHost()
        self.plugin_store = PluginStore(
            self.plugins_dir,
            extensions_local_dir=extensions_local_dir,
            catalog_url=catalog_url,
            allow_local_urls=allow_local_urls,
        )
        self._services: dict[str, BaseIntegration] = {}
        self._plugin_meta: dict[str, dict[str, Any]] = {}
        self._latest_versions: dict[str, str] = {}
        self._configs: dict[str, dict[str, Any]] = {}
        self._now_playing: dict[str, Any] = {}
        self._last_error: dict[str, str] = {}
        self._usage_stats: dict[str, dict[str, Any]] = {}

        # 核心零预装：仅发现并加载用户已按需安装在 runtime/plugins/ 下的扩展插件
        self.reload_installed_plugins()
        self._load_configs()

    def register(self, service: BaseIntegration, *, meta: dict[str, Any] | None = None) -> None:
        service.bind_host(self.host)
        if hasattr(service, "bind_oauth"):
            sid = service.service_id

            def save_tokens(updates):
                if self._services.get(sid) is not service:
                    raise ValueError("拓展已卸载或更新")
                self.secret_store.update_service(sid, updates)

            service.bind_oauth(lambda: self.secret_store.get_service(sid), save_tokens)
        self._services[service.service_id] = service
        if meta is not None:
            self._plugin_meta[service.service_id] = dict(meta)

    def reload_installed_plugins(self) -> list[str]:
        """扫描 plugins_dir 下已安装的插件并加载注册（单插件异常不影响其余插件与核心启动）。"""
        loaded_ids: list[str] = []
        self._services.clear()
        self._plugin_meta.clear()
        for item in self.plugin_store.discover_installed():
            pdir: Path = item["dir"]
            try:
                svc, info = self.plugin_store.load_plugin(pdir, register_module=True)
                self.register(svc, meta={**info.get("meta", {}), "manifest": info.get("manifest", {})})
                loaded_ids.append(svc.service_id)
            except Exception as err:
                pid = str(item.get("manifest", {}).get("plugin_id") or pdir.name)
                self._last_error[pid] = f"加载失败: {err}"
                logger.warning("加载扩展插件 %s 失败（已跳过）: %s", pid, err)
        return loaded_ids

    def _merge_service_config(self, service: BaseIntegration, saved: Any) -> dict[str, Any]:
        base = service.default_config()
        if isinstance(saved, dict):
            base.update(saved)
        return base

    def _load_configs(self) -> None:
        loaded: dict[str, Any] = {}
        if self.config_path.is_file():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded = raw
            except (OSError, json.JSONDecodeError):
                loaded = {}
        merged: dict[str, dict[str, Any]] = {}
        # 保留已记录的配置（即使插件暂未加载也不丢失，重装可平滑恢复）
        for k, v in loaded.items():
            if k != "_now_playing" and isinstance(v, dict):
                merged[k] = dict(v)
        for sid, svc in self._services.items():
            merged[sid] = self._merge_service_config(svc, loaded.get(sid))
        np_cfg = loaded.get("_now_playing")
        merged["_now_playing"] = {
            "enabled": bool(np_cfg.get("enabled", True)) if isinstance(np_cfg, dict) else True,
            "allow_in_group": bool(np_cfg.get("allow_in_group", False)) if isinstance(np_cfg, dict) else False,
        }
        self._configs = merged

    def _save_configs(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._configs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)

    def _activate_loaded_plugin(self, svc: BaseIntegration, info: dict[str, Any]) -> dict[str, Any]:
        sid = svc.service_id
        self.register(svc, meta={**info.get("meta", {}), "manifest": info.get("manifest", {})})
        existing_cfg = self._configs.get(sid)
        merged = self._merge_service_config(svc, existing_cfg)
        # 全新安装默认自动开启；原地升级已装拓展则保留用户原有的启停开关
        if existing_cfg is None:
            merged["enabled"] = True
        self._configs[sid] = merged
        self._last_error.pop(sid, None)
        self._save_configs()
        return self.get_service_summary(sid)

    async def fetch_catalog(self, *, force_remote: bool = False) -> dict[str, Any]:
        raw = await self.plugin_store.fetch_catalog(force_remote=force_remote)
        plugins_out: list[dict[str, Any]] = []
        latest_map: dict[str, str] = {}
        for p in raw.get("plugins") or []:
            if not isinstance(p, dict):
                continue
            pid = str(p.get("plugin_id") or "").strip()
            if not pid:
                continue
            latest_ver = str(p.get("version") or "").strip()
            if latest_ver:
                latest_map[pid] = latest_ver
            installed_svc = self._services.get(pid)
            installed_ver = installed_svc.plugin_version if installed_svc is not None else ""
            item = {
                "plugin_id": pid,
                "display_name": str(p.get("display_name") or pid),
                "version": latest_ver,
                "region": str(p.get("region") or "cn"),
                "category": str(p.get("category") or "companion"),
                "auth_mode": str(p.get("auth_mode") or "none"),
                "status": str(p.get("status") or "planned"),
                "summary": str(p.get("summary") or ""),
                "installed": installed_svc is not None,
                "installed_version": installed_ver,
                "update_available": bool(
                    installed_svc is not None
                    and latest_ver
                    and is_newer_version(latest_ver, installed_ver)
                ),
            }
            plugins_out.append(item)
        self._latest_versions = latest_map
        return {
            "schema_version": raw.get("schema_version", 1),
            "repo": str(raw.get("repo") or ""),
            "source": str(raw.get("source") or "local"),
            "catalog_url": str(raw.get("catalog_url") or ""),
            "remote_error": str(raw.get("remote_error") or ""),
            "plugins": plugins_out,
        }

    async def install_catalog_plugin(self, plugin_id: str) -> dict[str, Any]:
        svc, info = await self.plugin_store.install_from_catalog(plugin_id)
        item = self._activate_loaded_plugin(svc, info)
        catalog = await self.fetch_catalog(force_remote=False)
        return {"item": item, "summary": self.list_summary(), "catalog": catalog}

    async def install_zip_plugin(
        self,
        zip_bytes: bytes,
        *,
        source: str = "upload",
        source_url: str = "",
    ) -> dict[str, Any]:
        svc, info = self.plugin_store.install_from_zip_bytes(zip_bytes, source=source, source_url=source_url)
        item = self._activate_loaded_plugin(svc, info)
        catalog = await self.fetch_catalog(force_remote=False)
        return {"item": item, "summary": self.list_summary(), "catalog": catalog}

    async def install_url_plugin(self, url: str) -> dict[str, Any]:
        svc, info = await self.plugin_store.install_from_url(url)
        item = self._activate_loaded_plugin(svc, info)
        catalog = await self.fetch_catalog(force_remote=False)
        return {"item": item, "summary": self.list_summary(), "catalog": catalog}

    async def uninstall_plugin(self, plugin_id: str) -> dict[str, Any]:
        pid = validate_plugin_id(plugin_id)
        if pid not in self._services and not (self.plugins_dir / pid).exists():
            raise PluginError(f"插件「{pid}」尚未安装")
        self._services.pop(pid, None)
        self._plugin_meta.pop(pid, None)
        self._last_error.pop(pid, None)
        self._usage_stats.pop(pid, None)
        self._configs.pop(pid, None)
        self._save_configs()
        self.secret_store.clear_service(pid)
        self.plugin_store.uninstall_plugin(pid)
        catalog = await self.fetch_catalog(force_remote=False)
        return {"summary": self.list_summary(), "catalog": catalog}

    def get_config(self, service_id: str) -> dict[str, Any]:
        return dict(self._configs.get(service_id, {}))

    def update_service(
        self,
        service_id: str,
        *,
        config_updates: dict[str, Any] | None = None,
        secret_updates: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if service_id not in self._services:
            raise ValueError(f"未知或未安装的扩展插件: {service_id}")
        svc = self._services[service_id]
        cur = dict(self._configs.get(service_id, svc.default_config()))
        if hasattr(svc, "bind_oauth"):
            if secret_updates or set(config_updates or {}) - set(svc.default_config()):
                raise ValueError("请通过官方授权页面绑定")
            for key in ("enabled", "allow_in_group"):
                if key in (config_updates or {}) and not isinstance(config_updates[key], bool):
                    raise ValueError("启用和群聊权限必须为布尔值")
        if config_updates:
            for k, v in config_updates.items():
                if k in ("enabled", "allow_in_group"):
                    cur[k] = bool(v)
                elif isinstance(v, (str, int, float, bool)):
                    cur[k] = v.strip() if isinstance(v, str) else v
        if hasattr(svc, "bind_oauth") and cur.get("client_id") != self.get_config(service_id).get("client_id"):
            svc.reset_auth()
            self.secret_store.clear_service(service_id)
        self._configs[service_id] = cur
        self._save_configs()
        if secret_updates:
            self.secret_store.update_service(service_id, secret_updates)
        return self.get_service_summary(service_id)

    def clear_service_secrets(self, service_id: str) -> dict[str, Any]:
        if service_id not in self._services:
            raise ValueError(f"未知或未安装的扩展插件: {service_id}")
        svc = self._services[service_id]
        if hasattr(svc, "reset_auth"):
            svc.reset_auth()
        self.secret_store.clear_service(service_id)
        return self.get_service_summary(service_id)

    def update_now_playing(
        self,
        *,
        title: str = "",
        artist: str = "",
        album: str = "",
        source_app: str = "",
        playing: bool = True,
        allow_in_group: bool | None = None,
    ) -> dict[str, Any]:
        """接收外部（如 Windows SMTC 托盘小助手）上报的实时播放状态。"""
        if allow_in_group is not None:
            self._configs.setdefault("_now_playing", {"enabled": True, "allow_in_group": False})
            self._configs["_now_playing"]["allow_in_group"] = bool(allow_in_group)
            self._save_configs()
        clean_title = (title or "").strip()[:120]
        if not clean_title or not playing:
            if allow_in_group is None or not clean_title or not playing:
                if not (allow_in_group is not None and not clean_title and playing):
                    self._now_playing = {}
            return {
                "active": bool(self._now_playing),
                "allow_in_group": bool(self._configs.get("_now_playing", {}).get("allow_in_group", False)),
            }
        self._now_playing = {
            "title": clean_title,
            "artist": (artist or "").strip()[:80],
            "album": (album or "").strip()[:80],
            "source_app": (source_app or "").strip()[:40],
            "playing": True,
            "updated_at": time.time(),
        }
        return {
            "active": True,
            "allow_in_group": bool(self._configs.get("_now_playing", {}).get("allow_in_group", False)),
            **self._now_playing,
        }

    def get_now_playing_line(self, ctx: IntegrationContext) -> str | None:
        np_cfg = self._configs.get("_now_playing", {})
        if not np_cfg.get("enabled", True):
            return None
        if not self._now_playing:
            return None
        if (time.time() - float(self._now_playing.get("updated_at") or 0.0)) > self.NOW_PLAYING_TTL_SEC:
            self._now_playing = {}
            return None
        if ctx.scope_type == "group" and not np_cfg.get("allow_in_group", False):
            return None
        if ctx.scope_type == "private" and not ctx.is_owner:
            return None
        title = self._now_playing["title"]
        artist = self._now_playing.get("artist", "")
        app = self._now_playing.get("source_app", "")
        src_part = f"（{app}）" if app else ""
        song_part = f"{artist}《{title}》" if artist else f"《{title}》"
        return f"主人此刻正在播放{src_part}：{song_part}"

    def _can_read_ambient(self, svc: BaseIntegration, cfg: dict[str, Any], ctx: IntegrationContext) -> bool:
        if not cfg.get("enabled", False):
            return False
        if not svc.is_personal_ambient:
            return True
        if ctx.scope_type == "private":
            return bool(ctx.is_owner)
        return bool(cfg.get("allow_in_group", False))

    def _can_use_action(self, spec: ActionSpec, cfg: dict[str, Any], ctx: IntegrationContext) -> bool:
        if not cfg.get("enabled", False):
            return False
        if spec.permission == PERMISSION_OWNER_WRITE:
            return bool(ctx.is_owner)
        if spec.permission == PERMISSION_PERSONAL_READ:
            if ctx.scope_type == "private":
                return bool(ctx.is_owner)
            return bool(cfg.get("allow_in_group", False))
        return True

    async def refresh_ambient_caches(self) -> dict[str, str]:
        """后台定时刷新所有已启用连接器的状态缓存（单连接器出错不影响其他服务）。"""
        refreshed: dict[str, str] = {}
        for sid, svc in self._services.items():
            cfg = self.get_config(sid)
            if not cfg.get("enabled", False):
                continue
            secrets = self.secret_store.get_service(sid)
            if not svc.is_configured(cfg, secrets):
                continue
            try:
                line = await svc.refresh_cache(cfg, secrets)
                if line:
                    refreshed[sid] = line
                self._last_error.pop(sid, None)
            except Exception as err:
                self._last_error[sid] = f"{type(err).__name__}: {err}"
                logger.warning("刷新第三方集成 %s 缓存失败: %s", sid, err)
        return refreshed

    def _record_usage(self, service_id: str, kind: str, label: str, *, ok: bool = True) -> None:
        st = self._usage_stats.setdefault(
            service_id,
            {
                "action_calls": 0,
                "enrich_hits": 0,
                "ambient_hits": 0,
                "last_used_at": None,
                "last_used_kind": "",
                "last_used_label": "",
                "last_used_ok": True,
            },
        )
        if kind == "action":
            st["action_calls"] = int(st.get("action_calls") or 0) + 1
        elif kind == "enriched":
            st["enrich_hits"] = int(st.get("enrich_hits") or 0) + 1
        elif kind == "ambient":
            st["ambient_hits"] = int(st.get("ambient_hits") or 0) + 1
        st["last_used_at"] = time.time()
        st["last_used_kind"] = kind
        st["last_used_label"] = str(label or "")[:60]
        st["last_used_ok"] = bool(ok)

    def build_action_trace(
        self,
        op: dict[str, Any],
        res: ActionResult,
        *,
        has_media: bool = False,
    ) -> dict[str, Any]:
        sid = str(op.get("service") or "").strip()
        action = str(op.get("action") or "").strip()
        params = op.get("params") if isinstance(op.get("params"), dict) else {}
        svc = self._services.get(sid)
        display_name = svc.display_name if svc is not None else sid
        short_name = _short_service_name(sid, display_name)
        label = _format_action_label(action)
        param_brief = _summarize_action_params(params)
        summary_brief = re.sub(r"\s+", " ", str(res.summary or "")).strip()
        if param_brief and summary_brief:
            detail_str = f"{param_brief} · {summary_brief}"[:90]
        else:
            detail_str = (param_brief or summary_brief)[:90]
        return {
            "service": sid,
            "display_name": display_name,
            "short_name": short_name,
            "kind": "action",
            "action": action,
            "label": label,
            "detail": detail_str,
            "ok": bool(res.ok),
            "has_media": bool(has_media),
            "error": str(res.error or ""),
        }

    async def build_prompt_context(self, ctx: IntegrationContext, user_text: str) -> tuple[str, str]:
        """返回 `(ambient_and_enrichment_text, available_actions_guide)` 供本轮主提示词注入。"""
        ctx_text, actions_guide, _trace = await self.build_prompt_context_with_trace(ctx, user_text)
        return ctx_text, actions_guide

    async def build_prompt_context_with_trace(
        self,
        ctx: IntegrationContext,
        user_text: str,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        """返回 `(ambient_and_enrichment_text, available_actions_guide, trace_items)`。"""
        ambient_lines: list[str] = []
        enriched_lines: list[str] = []
        action_lines: list[str] = []
        trace: list[dict[str, Any]] = []

        np_line = self.get_now_playing_line(ctx)
        if np_line:
            ambient_lines.append(f"- {np_line}")
            trace.append(
                {
                    "service": "now_playing",
                    "display_name": "实时播放状态",
                    "short_name": _short_service_name("now_playing", "实时播放状态"),
                    "kind": "ambient",
                    "action": "",
                    "label": "实时播放",
                    "detail": np_line[:60],
                    "ok": True,
                    "has_media": False,
                    "error": "",
                }
            )

        for sid, svc in self._services.items():
            cfg = self.get_config(sid)
            if not cfg.get("enabled", False):
                continue
            secrets = self.secret_store.get_service(sid)
            if not svc.is_configured(cfg, secrets):
                continue

            short_name = _short_service_name(sid, svc.display_name)
            if self._can_read_ambient(svc, cfg, ctx):
                cached = svc.get_cached_ambient(cfg)
                if cached:
                    ambient_lines.append(f"- [{svc.display_name}] {cached}")
                    trace.append(
                        {
                            "service": sid,
                            "display_name": svc.display_name,
                            "short_name": short_name,
                            "kind": "ambient",
                            "action": "",
                            "label": "环境背景",
                            "detail": cached[:60],
                            "ok": True,
                            "has_media": False,
                            "error": "",
                        }
                    )
                    self._record_usage(sid, "ambient", "环境背景", ok=True)

            try:
                enriched = await svc.enrich_message(user_text, ctx, cfg, secrets)
                if enriched:
                    enriched_lines.append(f"- [{svc.display_name}预解析] {enriched}")
                    trace.append(
                        {
                            "service": sid,
                            "display_name": svc.display_name,
                            "short_name": short_name,
                            "kind": "enriched",
                            "action": "",
                            "label": "链接预解析",
                            "detail": enriched[:80],
                            "ok": True,
                            "has_media": False,
                            "error": "",
                        }
                    )
                    self._record_usage(sid, "enriched", "链接预解析", ok=True)
            except Exception as err:
                logger.warning("第三方链接预解析失败 (%s): %s", sid, err)

            for spec in svc.list_actions():
                if self._can_use_action(spec, cfg, ctx):
                    role_tag = "主人写操作" if spec.permission == PERMISSION_OWNER_WRITE else "查询"
                    action_lines.append(
                        f'  - service="{sid}", action="{spec.name}"（{role_tag}）：{spec.description}；params={spec.params_hint}'
                    )

        context_parts: list[str] = []
        if ambient_lines:
            context_parts.append(
                "当前已感知到的实时外部状态（自然聊到相关话题时可顺口接梗，别生硬播报）：\n"
                + "\n".join(ambient_lines)
            )
        if enriched_lines:
            context_parts.append("本条消息自动解析到的外部内容：\n" + "\n".join(enriched_lines))

        actions_guide = ""
        if action_lines:
            actions_guide = (
                "可选第三方连接动作（integration_op，平时不需要调用时省略或填 null）：\n"
                "当用户问到可借助已启用拓展插件解答的内容（如查别处天气、查萌娘百科/维基词条或配图、查 B站视频/热门/历史、查 Steam 游戏/折扣/在玩与成就）或主人明确要求执行遥控操作时，优先返回可选字段调用对应插件：\n"
                '"integration_op": {"service": "...", "action": "...", "params": {...}}\n'
                "当前可用动作：\n" + "\n".join(action_lines)
            )
        return "\n\n".join(context_parts), actions_guide, trace

    async def execute_op(self, op: dict[str, Any] | None, ctx: IntegrationContext) -> ActionResult | None:
        """严格校验三级隐私与主人写权限后执行模型请求的第三方动作。"""
        if not isinstance(op, dict):
            return None
        sid = str(op.get("service") or "").strip()
        action = str(op.get("action") or "").strip()
        params = op.get("params") if isinstance(op.get("params"), dict) else {}
        if not sid or not action or action == "none":
            return None
        svc = self._services.get(sid)
        if svc is None:
            return ActionResult(ok=False, summary=f"未安装或未注册的扩展插件：{sid}", error="unknown_service")
        label = _format_action_label(action)
        param_brief = _summarize_action_params(params)
        usage_label = f"{label}({param_brief})" if param_brief else label
        cfg = self.get_config(sid)
        if not cfg.get("enabled", False):
            res = ActionResult(ok=False, summary=f"扩展插件「{svc.display_name}」尚未启用", error="disabled")
            self._record_usage(sid, "action", usage_label, ok=False)
            return res
        spec = next((a for a in svc.list_actions() if a.name == action), None)
        if spec is None:
            res = ActionResult(ok=False, summary=f"插件「{svc.display_name}」不支持动作 {action}", error="unknown_action")
            self._record_usage(sid, "action", usage_label, ok=False)
            return res

        if not self._can_use_action(spec, cfg, ctx):
            if spec.permission == PERMISSION_OWNER_WRITE:
                res = ActionResult(ok=False, summary="该遥控操作仅限主人本人触发哦", error="owner_only")
            else:
                res = ActionResult(ok=False, summary="当前会话未开放此个人账号查询权限", error="scope_forbidden")
            self._record_usage(sid, "action", usage_label, ok=False)
            return res

        secrets = self.secret_store.get_service(sid)
        try:
            res = await svc.execute_action(
                action,
                params,
                ctx,
                cfg,
                secrets,
                lambda upd: self.update_service(sid, config_updates=upd),
            )
            self._last_error.pop(sid, None)
            self._record_usage(sid, "action", usage_label, ok=res.ok)
            return res
        except Exception as err:
            self._last_error[sid] = f"{type(err).__name__}: {err}"
            logger.warning("执行第三方动作失败 (%s.%s): %s", sid, action, err)
            res = ActionResult(ok=False, summary=f"{svc.display_name}调用失败：{err}", error=str(err))
            self._record_usage(sid, "action", usage_label, ok=False)
            return res

    async def test_service(self, service_id: str) -> dict[str, Any]:
        svc = self._services.get(service_id)
        if svc is None:
            raise ValueError(f"未知或未安装的扩展插件: {service_id}")
        cfg = self.get_config(service_id)
        secrets = self.secret_store.get_service(service_id)
        try:
            res = await svc.test_connection(cfg, secrets)
            self._last_error.pop(service_id, None)
            return res
        except Exception as err:
            self._last_error[service_id] = f"{type(err).__name__}: {err}"
            return {"ok": False, "detail": f"{type(err).__name__}: {err}"}

    def get_service_public_data(self, service_id: str, key: str) -> Any:
        svc = self._services.get(service_id)
        if svc is None:
            raise ValueError(f"未知或未安装的拓展功能: {service_id}")
        return svc.get_public_data(key)

    async def oauth(self, service_id: str, callback: str | None = None) -> dict[str, Any]:
        svc = self._services.get(service_id)
        if not svc or not hasattr(svc, "bind_oauth"):
            raise ValueError("该拓展不支持 OAuth")
        cfg = self.get_config(service_id)
        if callback is None:
            return {"url": svc.start_oauth(cfg)}
        await svc.finish_oauth(cfg, callback)
        self._last_error.pop(service_id, None)
        return {"item": self.get_service_summary(service_id), "summary": self.list_summary()}

    async def start_qr_login(self, service_id: str) -> dict[str, Any]:
        svc = self._services.get(service_id)
        if svc is None:
            raise ValueError(f"未知或未安装的扩展插件: {service_id}")
        cfg = self.get_config(service_id)
        return await svc.start_qr_login(cfg)

    async def poll_qr_login(self, service_id: str, qr_key: str) -> dict[str, Any]:
        svc = self._services.get(service_id)
        if svc is None:
            raise ValueError(f"未知或未安装的扩展插件: {service_id}")
        clean_key = str(qr_key or "").strip()
        if not clean_key:
            raise ValueError("缺少 qr_key 参数")
        cfg = self.get_config(service_id)

        def _save(updates: dict[str, str]) -> None:
            if updates:
                self.secret_store.update_service(service_id, updates)

        res = await svc.poll_qr_login(clean_key, cfg, _save)
        if isinstance(res, dict) and res.get("status") == "confirmed":
            res = dict(res)
            res["item"] = self.get_service_summary(service_id)
            res["summary"] = self.list_summary()
        return res

    def get_service_summary(self, service_id: str) -> dict[str, Any]:
        svc = self._services[service_id]
        cfg = self.get_config(service_id)
        secrets = self.secret_store.get_service(service_id)
        meta = self._plugin_meta.get(service_id, {})
        latest_ver = self._latest_versions.get(service_id, "")
        st = self._usage_stats.get(service_id, {})
        action_calls = int(st.get("action_calls") or 0)
        enrich_hits = int(st.get("enrich_hits") or 0)
        ambient_hits = int(st.get("ambient_hits") or 0)
        return {
            "service_id": svc.service_id,
            "display_name": svc.display_name,
            "plugin_version": svc.plugin_version,
            "installed_source": str(meta.get("source") or "local"),
            "installed_at": meta.get("installed_at"),
            "latest_version": latest_ver,
            "update_available": bool(latest_ver and is_newer_version(latest_ver, svc.plugin_version)),
            "region": svc.region,
            "auth_mode": svc.auth_mode,
            "category": svc.category,
            "description": svc.description,
            "is_personal_ambient": svc.is_personal_ambient,
            "enabled": bool(cfg.get("enabled", False)),
            "allow_in_group": bool(cfg.get("allow_in_group", False)),
            "configured": svc.is_configured(cfg, secrets),
            "config": cfg,
            "config_schema": svc.config_schema(),
            "secret_fields": svc.secret_fields(),
            "setup_guide": svc.setup_guide(),
            "secrets_masked": ({"oauth": "已绑定"} if secrets else {}) if hasattr(svc, "bind_oauth")
                              else self.secret_store.masked_summary(service_id),
            "cached_ambient": svc.get_cached_ambient(cfg) or "",
            "last_error": self._last_error.get(service_id, ""),
            "usage": {
                "action_calls": action_calls,
                "enrich_hits": enrich_hits,
                "ambient_hits": ambient_hits,
                "total_active": action_calls + enrich_hits,
                "last_used_at": st.get("last_used_at"),
                "last_used_kind": str(st.get("last_used_kind") or ""),
                "last_used_label": str(st.get("last_used_label") or ""),
                "last_used_ok": bool(st.get("last_used_ok", True)),
            },
            "actions": [
                {
                    "name": a.name,
                    "description": a.description,
                    "permission": a.permission,
                    "needs_followup": a.needs_followup,
                }
                for a in svc.list_actions()
            ],
        }

    def list_summary(self) -> dict[str, Any]:
        items = [self.get_service_summary(sid) for sid in self._services]
        np_active = bool(
            self._now_playing
            and (time.time() - float(self._now_playing.get("updated_at") or 0.0)) <= self.NOW_PLAYING_TTL_SEC
        )
        return {
            "items": items,
            "installed_count": len(items),
            "enabled_count": sum(1 for x in items if x["enabled"]),
            "host_user_location": self.host.get_user_location(),
            "now_playing": {
                "active": np_active,
                "title": self._now_playing.get("title", "") if np_active else "",
                "artist": self._now_playing.get("artist", "") if np_active else "",
                "source_app": self._now_playing.get("source_app", "") if np_active else "",
                "allow_in_group": bool(self._configs.get("_now_playing", {}).get("allow_in_group", False)),
            },
        }
