"""GitHub 开源仓库自动同步、模型冲突融合与自愈热部署拓展插件。"""

from __future__ import annotations

import time
from typing import Any, Callable

from dafeiyu_lite.integrations.base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_OWNER_WRITE,
)
from dafeiyu_lite.self_updater import (
    DEFAULT_BRANCH,
    DEFAULT_REPO_URL,
    DEFAULT_RESTART_COMMAND,
    UpdateSettings,
)


class RepoAutoUpdaterIntegration(BaseIntegration):
    """绑定 dafeiyu-lite GitHub 仓库，自动检查更新、模型融合冲突、验收测试并热部署重启。"""

    service_id = "repo_auto_updater"
    display_name = "GitHub 仓库自动同步与部署"
    plugin_version = "1.0.0"
    region = "global"
    auth_mode = "none"
    category = "productivity"
    is_personal_ambient = True
    description = (
        "绑定 dafeiyu-lite 对应的 GitHub 开源仓库（默认 Zuo-yan/dafeiyu-lite，也可改为你的 Fork 或任意兼容分支）。"
        "检测到新提交后在隔离工作区三路合并，有冲突自动调用模型融合新功能与本地改动，跑通语法、DOM/CSP 与单元测试门禁后自动备份部署并由独立看门狗重启自检，启动失败自动回滚。"
    )

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "allow_in_group": False,
            "repo_url": DEFAULT_REPO_URL,
            "branch": DEFAULT_BRANCH,
            "sync_mode": "auto",
            "check_interval_hours": "6",
            "auto_restart": "true",
            "restart_command": DEFAULT_RESTART_COMMAND,
            "run_unit_tests": "true",
            "allow_web_auth_update": "false",
        }

    def config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "repo_url",
                "label": "绑定的 GitHub 仓库（支持 owner/repo 或 HTTPS 链接）",
                "type": "text",
                "default": DEFAULT_REPO_URL,
                "placeholder": DEFAULT_REPO_URL,
            },
            {
                "key": "branch",
                "label": "追踪分支",
                "type": "text",
                "default": DEFAULT_BRANCH,
                "placeholder": "main",
            },
            {
                "key": "sync_mode",
                "label": "发现新提交后的执行策略",
                "type": "select",
                "default": "auto",
                "options": [
                    {"value": "auto", "label": "全自动闭环：合并 + 测试 + 热部署重启（推荐）"},
                    {"value": "confirm", "label": "半自动确认：暂存区预合并与测试，待确认后再部署"},
                    {"value": "manual", "label": "仅手动触发：不定时轮询，仅在控制台或私聊指令时更新"},
                ],
            },
            {
                "key": "check_interval_hours",
                "label": "自动轮询检查间隔",
                "type": "select",
                "default": "6",
                "options": [
                    {"value": "1", "label": "每 1 小时检查一次"},
                    {"value": "3", "label": "每 3 小时检查一次"},
                    {"value": "6", "label": "每 6 小时检查一次（推荐）"},
                    {"value": "12", "label": "每 12 小时检查一次"},
                    {"value": "24", "label": "每 24 小时检查一次"},
                ],
            },
            {
                "key": "auto_restart",
                "label": "同步新代码后自动重启并健康自检",
                "type": "select",
                "default": "true",
                "options": [
                    {"value": "true", "label": "开启（推荐，独立看门狗重启并在异常时自动回滚）"},
                    {"value": "false", "label": "关闭（仅热替换代码文件，稍后手动重启生效）"},
                ],
            },
            {
                "key": "run_unit_tests",
                "label": "部署前执行自动化单元测试门禁",
                "type": "select",
                "default": "true",
                "options": [
                    {"value": "true", "label": "开启（推荐：Python 语法 + DOM/CSP + Node + 单元测试）"},
                    {"value": "false", "label": "精简（仅执行语法与前端 DOM/CSP 校验，更快）"},
                ],
            },
            {
                "key": "restart_command",
                "label": "服务重启命令（适配 systemd / Docker / 自定义脚本）",
                "type": "text",
                "default": DEFAULT_RESTART_COMMAND,
                "placeholder": DEFAULT_RESTART_COMMAND,
            },
            {
                "key": "allow_web_auth_update",
                "label": "是否允许覆盖登录鉴权模块（web_auth.py）",
                "type": "select",
                "default": "false",
                "options": [
                    {"value": "false", "label": "保护不覆盖（默认推荐，避免改动线上鉴权逻辑）"},
                    {"value": "true", "label": "允许随仓库同步更新"},
                ],
            },
        ]

    def secret_fields(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "github_token",
                "label": "GitHub Personal Access Token（可选，公开仓库无需填写）",
                "placeholder": "仅绑定私有仓库或需要提高访问速率时填写 ghp_... / github_pat_...",
            }
        ]

    def setup_guide(self) -> dict[str, Any]:
        return {
            "title": "GitHub 仓库自动同步与热部署指南",
            "summary": (
                "开启本拓展后，大肥鱼会在隔离暂存区（runtime/updater/repo）追踪绑定的 GitHub 仓库。"
                "即使你的生产目录不是 git 克隆部署的，也能自动建立基线、三路合并新功能、调用模型解决冲突、跑通测试后安全热部署。"
            ),
            "modes": [
                {
                    "badge": "公开仓库 · 开箱即用",
                    "title": "免 Token 自动同步",
                    "items": [
                        "默认直接绑定开源主仓 Zuo-yan/dafeiyu-lite（main 分支）",
                        "无需配置任何 GitHub Token，安装启用即自动巡检",
                        "绝对保护 runtime/、data/stickers/、data/persona_v2.md 与 .env",
                    ],
                },
                {
                    "badge": "私有仓库 / Fork 定制",
                    "title": "支持私有仓与自定义重启",
                    "items": [
                        "可改绑自己的 Fork 仓库或私有仓，填入只读 Contents 权限的 PAT",
                        "遇到本地自定义代码与上游冲突时，自动调用模型融合双方功能并自修",
                        "每次部署自动保留最近 2 份代码快照，启动失败看门狗自动回滚",
                    ],
                },
            ],
            "quick_links": [
                {
                    "label": "前往 dafeiyu-lite 开源主仓库",
                    "url": "https://github.com/Zuo-yan/dafeiyu-lite",
                    "desc": "查看最新提交、版本号与更新日志",
                },
                {
                    "label": "申请 GitHub Fine-grained Token（仅私有仓需要）",
                    "url": "https://github.com/settings/personal-access-tokens/new",
                    "desc": "仅勾选目标仓库的 Contents: Read-only 即可，切勿给写权限",
                },
            ],
            "steps": [
                {
                    "title": "确认仓库地址与分支",
                    "detail": "公开追踪官方主仓可直接保持默认 https://github.com/Zuo-yan/dafeiyu-lite 与 main；若部署的是自己的 Fork，替换为你的 owner/repo。",
                },
                {
                    "title": "选择执行策略与重启命令",
                    "detail": "推荐保持「全自动闭环」与「开启自动重启」。Linux systemd 服务器使用默认 sudo -n systemctl restart dafeiyu-lite.service（需免密 sudo）；容器或其它环境可改为对应重启脚本。",
                },
                {
                    "title": "点击「测试连通」或「立即检查更新」",
                    "detail": "确认服务器 git 正常、仓库可拉取且状态面板显示本地与远端版本后，保存配置即可进入自动巡检。",
                },
            ],
            "faq": [
                {
                    "q": "会不会覆盖我的记忆数据库、表情包、人设或 .env 密钥？",
                    "a": "绝对不会。更新引擎硬编码了受保护清单，永不触碰 runtime/、.venv/、.env、data/stickers/、data/persona_v2.md；且默认同样保护 web_auth.py。",
                },
                {
                    "q": "如果上游合并后代码有 bug 导致机器人起不来怎么办？",
                    "a": "第一道防线：上线前在隔离暂存区跑通 Python 编译、前端 DOM/CSP、Node 语法与单元测试门禁，不通过直接中止不碰线上代码。第二道防线：Linux systemd 下通过独立看门狗重启并轮询 /api/status，65 秒未就绪会自动还原备份并重新拉起旧版本。",
                },
                {
                    "q": "会额外占用很多服务器内存吗？",
                    "a": "不会。无冲突时纯 git 三路合并几乎零开销；有代码冲突时直接复用大肥鱼已连接的现有主模型通道逐文件融合，不新起额外 AI 进程。",
                },
            ],
            "examples": [
                "大肥鱼，帮我检查一下 GitHub 仓库有没有新版本",
                "大肥鱼，把仓库最新更新合并并部署到服务器上",
                "大肥鱼，把代码回滚到上一个备份版本",
            ],
            "tip": "安全提示：聊天触发更新、部署与回滚均属于「主人写操作」，仅已绑定的主人本人可触发，群友无法调用。",
        }

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return (
            ActionSpec(
                name="check_updates",
                description="检查绑定的 GitHub 仓库是否有新提交并返回待更新列表（仅主人）",
                permission=PERMISSION_OWNER_WRITE,
                params_hint="{}",
                needs_followup=True,
            ),
            ActionSpec(
                name="sync_and_deploy",
                description="检查 GitHub 仓库新提交、自动三路合并与模型融合冲突、跑通门禁测试并热部署重启（仅主人）",
                permission=PERMISSION_OWNER_WRITE,
                params_hint='{"apply_deploy": true}',
                needs_followup=True,
            ),
            ActionSpec(
                name="rollback_last",
                description="回滚到最近一次自动更新前的代码快照并重启服务（仅主人）",
                permission=PERMISSION_OWNER_WRITE,
                params_hint="{}",
                needs_followup=True,
            ),
        )

    def _get_updater(self):
        return self.host_self_updater()

    def get_cached_ambient(self, config: dict[str, Any]) -> str | None:
        updater = self._get_updater()
        if updater is None:
            return None
        snap = updater.get_snapshot(UpdateSettings.from_plugin(config))
        status = str(snap.get("status") or "idle")
        local_ver = str(snap.get("local_version") or "")
        remote_ver = str(snap.get("remote_version") or "")
        behind = int(snap.get("behind_count") or 0)
        if status == "update_available" and behind > 0:
            v_hint = f"（远端 v{remote_ver}）" if remote_ver else ""
            return f"GitHub 仓库有 {behind} 条新提交待同步{v_hint}，当前本地 v{local_ver}"
        if status == "ready_to_deploy":
            return f"GitHub 新版本 v{remote_ver or local_ver} 已在暂存区预合并并通过门禁测试，等待确认部署"
        if status == "deployed" and snap.get("last_deployed_at"):
            age_h = (time.time() - float(snap.get("last_deployed_at") or 0.0)) / 3600.0
            if age_h <= 24.0:
                summary = str(snap.get("last_run_summary") or "").strip()
                return f"刚完成仓库自动升级至 v{local_ver}" + (f"：{summary[:80]}" if summary else "")
        if status == "rolled_back":
            return f"最近一次自动更新因启动自检未通过已自动回滚至 v{local_ver}"
        if snap.get("last_checked_at"):
            return f"已绑定 {snap.get('repo_slug') or snap.get('repo_url')}（{snap.get('branch') or 'main'}）· 当前 v{local_ver} 已最新"
        return None

    async def refresh_cache(self, config: dict[str, Any], secrets: dict[str, str]) -> str | None:
        # 避免常规 15 分钟环境刷新频繁 git fetch；真正的按周期检查由 RuntimeHub 生命周期按 check_interval_hours 调度
        return self.get_cached_ambient(config)

    async def execute_action(
        self,
        action: str,
        params: dict[str, Any],
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
        update_config: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ActionResult:
        updater = self._get_updater()
        if updater is None:
            return ActionResult(ok=False, summary="宿主未初始化自更新引擎", error="updater_unavailable")

        settings = UpdateSettings.from_plugin(config, secrets)

        if action == "check_updates":
            res = await updater.check_updates(settings)
            if not res.get("ok"):
                return ActionResult(ok=False, summary=f"检查仓库更新失败：{res.get('error')}", error=str(res.get("error") or ""))
            if not res.get("has_update"):
                return ActionResult(
                    ok=True,
                    summary=f"绑定仓库 {res.get('repo_slug') or res.get('repo_url')}（{res.get('branch')}）当前已是最新（本地 v{res.get('local_version')}）",
                    data=res,
                    needs_followup=True,
                )
            titles = "；".join(c["subject"] for c in (res.get("pending_commits") or [])[:5])
            return ActionResult(
                ok=True,
                summary=f"发现 {res.get('behind_count')} 条上游新提交（远端 v{res.get('remote_version') or '?'} / {res.get('remote_sha')}）：{titles}",
                data=res,
                needs_followup=True,
            )

        if action == "sync_and_deploy":
            raw_apply = params.get("apply_deploy")
            apply_deploy = True if raw_apply is None else bool(raw_apply)
            res = await updater.run_update(settings, apply_deploy=apply_deploy, trigger="chat_owner")
            if not res.get("ok"):
                return ActionResult(ok=False, summary=f"自动合并部署失败：{res.get('error')}", error=str(res.get("error") or ""), needs_followup=True)
            if not res.get("updated"):
                return ActionResult(ok=True, summary=str(res.get("message") or "当前已是最新版本"), data=res, needs_followup=True)
            if res.get("deployed"):
                restart_note = "，已拉起看门狗重启并做健康自检（稍等十来秒即可生效）" if res.get("restarting") else "（未开启自动重启）"
                ai_files = res.get("ai_resolved_files") or []
                ai_note = f"，其中模型智能融合了 {len(ai_files)} 个冲突文件" if ai_files else "（全部干净合并）"
                return ActionResult(
                    ok=True,
                    summary=f"已将 v{res.get('from_version')} 升级至 v{res.get('to_version')}{ai_note}{restart_note}。变更摘要：{res.get('summary')}",
                    data=res,
                    needs_followup=True,
                )
            return ActionResult(
                ok=True,
                summary=f"已在暂存区预合并 v{res.get('to_version')} 并通过全部测试门禁，等待确认部署。摘要：{res.get('summary')}",
                data=res,
                needs_followup=True,
            )

        if action == "rollback_last":
            res = await updater.rollback(settings)
            if not res.get("ok"):
                return ActionResult(ok=False, summary=f"回滚失败：{res.get('error')}", error=str(res.get("error") or ""), needs_followup=True)
            return ActionResult(
                ok=True,
                summary=f"已回滚至快照 {res.get('backup')}（v{res.get('to_version')}，恢复 {res.get('restored_files')} 个文件）"
                        + ("，正在重启服务" if res.get("restarting") else ""),
                data=res,
                needs_followup=True,
            )

        return ActionResult(ok=False, summary=f"不支持的动作：{action}", error="unknown_action")

    async def test_connection(self, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
        updater = self._get_updater()
        if updater is None:
            return {"ok": False, "detail": "宿主未挂载自更新引擎"}
        settings = UpdateSettings.from_plugin(config, secrets)
        res = await updater.check_updates(settings)
        if not res.get("ok"):
            return {"ok": False, "detail": f"连接仓库失败：{res.get('error')}"}
        if res.get("has_update"):
            return {
                "ok": True,
                "detail": (
                    f"连通正常！仓库 {res.get('repo_slug') or res.get('repo_url')} ({res.get('branch')}) "
                    f"发现 {res.get('behind_count')} 条新提交（本地 v{res.get('local_version')} -> 远端 v{res.get('remote_version') or '?'} / {res.get('remote_sha')}）"
                ),
            }
        return {
            "ok": True,
            "detail": (
                f"连通正常！仓库 {res.get('repo_slug') or res.get('repo_url')} ({res.get('branch')}) "
                f"当前已是最新（v{res.get('local_version')} @ {res.get('remote_sha')}）"
            ),
        }


def create_integration() -> BaseIntegration:
    return RepoAutoUpdaterIntegration()
