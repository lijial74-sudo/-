"""第三方集成连接器抽象基类、权限分级与标准动作契约。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

PERMISSION_PUBLIC_QUERY = "public_query"      # 公共只读查询：群聊私聊全员可用
PERMISSION_PERSONAL_READ = "personal_read"    # 个人状态读取：默认仅私聊，可在控制台单应用放行群聊感知
PERMISSION_OWNER_WRITE = "owner_write"        # 遥控写操作：硬性仅限已确认主人本人（is_owner=True）


@dataclass(slots=True, frozen=True)
class ActionSpec:
    """暴露给大模型的可调用动作契约。"""

    name: str
    description: str
    permission: str = PERMISSION_PUBLIC_QUERY
    params_hint: str = ""
    needs_followup: bool = False  # True=查完外部数据后喂回主模型生成自然回复；False=直接落库/执行并反馈


@dataclass(slots=True)
class ActionResult:
    """动作执行结果。"""

    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    needs_followup: bool = False
    error: str = ""
    media_bytes: bytes | None = None
    media_mime: str = ""
    media_caption: str = ""


@dataclass(slots=True, frozen=True)
class IntegrationContext:
    """单轮对话的权限与会话上下文。"""

    scope_type: str       # "private" | "group"
    scope_key: str
    is_owner: bool
    sender_label: str = ""


@dataclass(slots=True, frozen=True)
class IntegrationHost:
    """宿主只读上下文回调，供按需加载的扩展插件安全读取非敏感运行时设置。"""

    get_user_location: Callable[[], str] = lambda: ""
    get_user_timezone: Callable[[], str] = lambda: "Asia/Shanghai"
    get_user_region_value: Callable[[], str] = lambda: ""
    get_user_coords: Callable[[], tuple[float, float, str] | None] = lambda: None
    get_bot_location: Callable[[], str] = lambda: ""
    get_bot_coords: Callable[[], tuple[float, float, str] | None] = lambda: None
    is_bot_weather_enabled: Callable[[], bool] = lambda: False
    get_self_updater: Callable[[], Any] = lambda: None


class BaseIntegration(ABC):
    """所有第三方接入插件（天气 / B站 / 网易云 / 百科 / Spotify / Discord / Steam 等）的统一基类。"""

    service_id: str = ""
    display_name: str = ""
    plugin_version: str = "1.0.0"
    region: str = "cn"          # "cn" | "global"
    auth_mode: str = "none"     # "none" | "api_key" | "oauth2" | "qr_cookie"
    category: str = "companion" # "companion" | "media" | "productivity" | "social" | "knowledge"
    description: str = ""
    is_personal_ambient: bool = True  # 状态感知是否涉及个人隐私（默认私聊可见，可单应用勾选允许群聊）

    def bind_host(self, host: IntegrationHost) -> None:
        """由 IntegrationManager 在插件加载后注入只读宿主能力。"""
        self._host = host

    def host_user_location(self) -> str:
        host = getattr(self, "_host", None)
        if host is None:
            return ""
        try:
            return str(host.get_user_location() or "").strip()
        except Exception:
            return ""

    def host_user_timezone(self) -> str:
        host = getattr(self, "_host", None)
        if host is None:
            return "Asia/Shanghai"
        try:
            return str(host.get_user_timezone() or "Asia/Shanghai").strip() or "Asia/Shanghai"
        except Exception:
            return "Asia/Shanghai"

    def host_user_region_value(self) -> str:
        host = getattr(self, "_host", None)
        if host is None:
            return ""
        try:
            return str(host.get_user_region_value() or "").strip()
        except Exception:
            return ""

    def host_user_coords(self) -> tuple[float, float, str] | None:
        host = getattr(self, "_host", None)
        if host is None:
            return None
        try:
            return host.get_user_coords()
        except Exception:
            return None

    def host_bot_location(self) -> str:
        host = getattr(self, "_host", None)
        if host is None:
            return ""
        try:
            return str(host.get_bot_location() or "").strip()
        except Exception:
            return ""

    def host_bot_coords(self) -> tuple[float, float, str] | None:
        host = getattr(self, "_host", None)
        if host is None:
            return None
        try:
            return host.get_bot_coords()
        except Exception:
            return None

    def host_bot_weather_enabled(self) -> bool:
        host = getattr(self, "_host", None)
        if host is None:
            return False
        try:
            return bool(host.is_bot_weather_enabled())
        except Exception:
            return False

    def host_self_updater(self) -> Any:
        host = getattr(self, "_host", None)
        if host is None:
            return None
        try:
            return host.get_self_updater()
        except Exception:
            return None

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "allow_in_group": False,
        }

    def config_schema(self) -> list[dict[str, Any]]:
        """返回供控制台动态渲染的非敏感配置字段定义。

        支持 `type`:
        - `"text"` / `"number"`: 普通文本或数值输入框
        - `"select"`: 固定下拉选项，可提供 `groups: [{"label": ..., "options": [{"value": ..., "label": ...}]}]`
          或 `options: [{"value": ..., "label": ...}]`
        """
        return []

    def secret_fields(self) -> list[dict[str, Any]]:
        """返回供控制台脱敏录入的密钥字段定义（保存在 integration_secrets.json）。"""
        return []

    def setup_guide(self) -> dict[str, Any] | None:
        """可选：返回供控制台抽屉渲染的分步接入向导（title / summary / steps / tip）。"""
        return None

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        return True

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return ()

    async def refresh_cache(self, config: dict[str, Any], secrets: dict[str, str]) -> str | None:
        """后台定时刷新内存状态缓存，返回简短中文状态摘要。"""
        return None

    def get_cached_ambient(self, config: dict[str, Any]) -> str | None:
        """零延迟返回当前内存缓存的状态感知文本（绝不阻塞主对话）。"""
        return None

    async def enrich_message(
        self,
        text: str,
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
    ) -> str | None:
        """检测到消息包含特定平台链接或 ID（如 BV号/歌单链接）时，推理前自动预解析。"""
        return None

    @abstractmethod
    async def execute_action(
        self,
        action: str,
        params: dict[str, Any],
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
        update_config: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ActionResult:
        """执行模型发出的受控读写动作。"""

    @abstractmethod
    async def test_connection(self, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
        """控制台一键连通性测试与实时预览。"""

    async def start_qr_login(self, config: dict[str, Any]) -> dict[str, Any]:
        """可选：发起控制台扫码登录流程，返回 `qr_key`、`qr_svg_data_uri` 与提示文案。"""
        raise NotImplementedError("该插件不支持扫码登录")

    async def poll_qr_login(
        self,
        qr_key: str,
        config: dict[str, Any],
        save_secrets: Callable[[dict[str, str]], None],
    ) -> dict[str, Any]:
        """可选：轮询扫码状态（waiting / scanned / confirmed / expired / error），确认后通过 save_secrets 安全落盘。"""
        raise NotImplementedError("该插件不支持扫码登录")

    def get_public_data(self, key: str) -> Any:
        """可选：返回供控制台按需拉取的只读静态/结构化数据（如全球行政区划树）。"""
        raise KeyError(f"拓展 {self.service_id} 不存在数据项：{key}")
