"""第三方账号与外部 API 连接中心（核心零预装插件宿主 + 三级隐私/主人写权限门控）。"""

from .base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    IntegrationHost,
    PERMISSION_OWNER_WRITE,
    PERMISSION_PERSONAL_READ,
    PERMISSION_PUBLIC_QUERY,
)
from .manager import IntegrationManager, sanitize_qq_outbound_urls
from .plugins import DEFAULT_CATALOG_URL, PluginError, PluginStore
from .qr_svg import encode_qr_svg_data_uri
from .secrets import IntegrationSecretStore

__all__ = [
    "ActionResult",
    "ActionSpec",
    "BaseIntegration",
    "DEFAULT_CATALOG_URL",
    "IntegrationContext",
    "IntegrationHost",
    "IntegrationManager",
    "IntegrationSecretStore",
    "PERMISSION_OWNER_WRITE",
    "PERMISSION_PERSONAL_READ",
    "PERMISSION_PUBLIC_QUERY",
    "PluginError",
    "PluginStore",
    "encode_qr_svg_data_uri",
    "sanitize_qq_outbound_urls",
]
