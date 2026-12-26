"""QQ 官方富媒体图片/表情包上传与发送（支持 jpg / png / gif / webp）。"""

from __future__ import annotations

import base64
from pathlib import Path

from botpy.http import Route

from .config import PACKAGE_ROOT

# 旧版 3 张基础映射保留用于离线/测试回退，正式运行时优先走 SQLite stickers 表
STICKERS: dict[str, str] = {
    "肥鱼心虚": "肥鱼心虚.jpg",
    "肥鱼先养着": "肥鱼先养着.jpg",
    "肥鱼累瘫": "肥鱼累瘫.png",
}
DEFAULT_STICKER_DIR = PACKAGE_ROOT / "data" / "stickers"
MAX_STICKER_BYTES = 10 * 1024 * 1024


async def send_image_bytes(
    http: object,
    message: object,
    image: bytes,
    *,
    private: bool,
    sequence: int = 1,
) -> None:
    """将内存中的静/动图字节上传至 QQ 富媒体端点（file_type=1）并被动回复。"""
    if not 0 < len(image) <= MAX_STICKER_BYTES:
        raise ValueError(f"图片文件大小超限或为空: {len(image)} bytes")
    if private:
        route = Route("POST", "/v2/users/{openid}/files", openid=message.author.user_openid)
    else:
        route = Route("POST", "/v2/groups/{group_openid}/files", group_openid=message.group_openid)
    uploaded = await http.request(
        route,
        json={
            "file_type": 1,
            "file_data": base64.b64encode(image).decode("ascii"),
            "srv_send_msg": False,
        },
    )
    await message.reply(msg_type=7, media={"file_info": uploaded["file_info"]}, msg_seq=sequence)


async def send_sticker(
    http: object,
    message: object,
    name: str,
    *,
    private: bool,
    sequence: int = 1,
    sticker_dir: Path = DEFAULT_STICKER_DIR,
    file_name: str | None = None,
) -> None:
    """将本地静/动图表情包上传到 QQ 富媒体端点（file_type=1）并被动回复。"""
    target_name = file_name or STICKERS[name]
    image = (sticker_dir / target_name).read_bytes()
    await send_image_bytes(http, message, image, private=private, sequence=sequence)
