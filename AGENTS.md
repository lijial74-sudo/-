---
description: 大肥鱼轻量单服务 QQ 机器人 (dafeiyu-lite) 核心架构红线、CSP 约束、小机内存护栏与发布规范
---

# dafeiyu-lite 项目工程红线

## 1. 公网 Caddy CSP 与鉴权保护
- 公网控制台（`https://dafeiyu.example.com/`）启用严格 CSP（`default-src 'self'; img-src 'self' data:`）且反代至本地 WebUI。
- **严禁引入任何外部 CDN 资源**（字体、图标、JS/CSS 库均须内联或本地静态托管）。
- **严禁使用 `blob:` / `URL.createObjectURL`** 做本地图片预览（手机端与公网会被 CSP 拦截），统一使用 `FileReader.readAsDataURL()`，后端图片格式校验优先以文件魔数 `image_extension()` 为准。
- **严禁在 HTML/JS 中引入内联事件处理属性**（如 `onclick=`），统一通过 `addEventListener` 绑定。
- 部署前必须核对远端 `dafeiyu_lite/web_auth.py` 与本地 SHA256 一致，严禁覆盖或削弱公网登录鉴权中间件。

## 2. 极简人设与动态上下文隔离
- `data/persona_v2.md` 必须保持极简且 `< 1500` 字节，禁止把运行态信息、路由说明或工具列表硬编码进人设文件。
- 模型路由自知、时空自知（美国俄勒冈太平洋时间 ↔ 中国北京时间）等动态状态必须每轮通过 `persona.py` / `runtime_hub.py` 动态注入。
- 生产服务器系统时区为 `Etc/UTC`，凡涉及时间展示或计算一律显式使用 `zoneinfo.ZoneInfo`，禁止依赖系统本地时钟。

## 3. 小机内存护栏与 `agy_acp` 协议卫生
- 生产机仅 952 MiB 物理内存（`dafeiyu-lite.service` 配置 `MemoryHigh=680M / MemoryMax=820M`）。
- **禁止在 `chat_turn()` 推理期间并发启动 `agy usage` 子进程**：必须传 `defer_refresh=True`，并在释放 `limiter.lock` 后的空闲窗口错峰刷新，叠加失败冷却期；`agy usage --json` 超时时直接抛出止损，严禁紧接着再跑第二次 `agy usage`。
- `AgyAcpBackend` 必须区分控制面超时（`initialize` / `session/new` / `session/set_model`，触发 `_terminate_proc()` 重建自愈）与推理超时（发送 `session/cancel` 后立即交棒容灾路由），且 `_rpc_call` 必须按 `expected_session_id` 过滤 `session/update` 防止旧会话流式串台。
- **配额容灾策略（`v0.11.0+`）**：已移除模型 10% / 15% 配额强制熔断，仅在某池 `0%` 耗尽时优先跨池容灾；严禁在后端或前端兜底逻辑中重新硬编码 10% / 15% 熔断红线。
- **零依赖向量引擎与 API 熔断降级**：生产环境 venv 不含 `numpy`/`Pillow`，向量存储与余弦检索必须保持纯 Python `array('f')` + `math.sumprod`；`gemini-embedding-2` 与 `Decision 2` 须支持 AI Studio ⇄ Vertex AI 双渠道热备与独立熔断器，遇限流/故障 0ms 无阻塞降级到 FTS5 或跳过，绝不拖慢主对话。
- **长效 ACP 窗口与记忆整合护栏**：切换聊天窗口严禁读取本地 `agy` 原始历史文件（防越权与群/私聊上下文串台），统一使用滚动摘要 + 近期轮次 + L3 情景向量召回；记忆整合必须严格保护 `pinned=1`，仅执行可一键回滚的软归档。

## 4. 安全与线上零打扰
- 严禁打印、记录或提交任何密钥、密码、OpenID 或 OAuth 凭据。
- 严禁向真实 QQ 群或私聊发送测试消息；联调仅可使用离线单测或 WebUI 试聊沙箱。
- 打包部署严禁覆盖远端 `runtime/`（含 SQLite 与 `settings.json`）、`data/stickers/` 线上表情包或 `/etc/dafeiyu-lite.env`。

## 5. 版本递增、更新记录与控制台同步
- **单一公开数据源（严禁删除历史）**：`dafeiyu_lite/web_assets/changelog.json` 是控制台「更新记录」（`GET /api/changelog` → `#tab-changelog`）与公网登录页「更新记录」弹窗（`GET /_login/assets/changelog.json` → `#changelog-modal`）共用的唯一更新记录文件。**任何部署、迁移、二开或协助用户部署的 Agent 都必须完整保留自 `v0.5.4` 起的全部历史条目，严禁删除、清空、截断或覆盖重写已有版本记录**，也不得在打包部署时排除该文件。
- **四处版本号同步递增**：每次改动并验证通过后，必须同步更新以下 4 处版本号，并在回复与 Git 提交信息中标明当前版本号（如 `(vX.Y.Z)`）：
  1. `VERSION`
  2. `dafeiyu_lite/__init__.py`（`__version__`）
  3. `README.md`
  4. `dafeiyu_lite/web_assets/changelog.json`（更新顶层 `current_version`，并在 `releases` 数组**最前面**新增一条记录，保留全部历史条目）
- **条目格式与自动校验**：新条目须严格遵循 `{"version": "X.Y.Z", "date": "YYYY-MM-DD", "tag": "最新|架构|功能|优化|修复|规范", "title": "简短标题", "highlights": ["变更要点..."]}`（`version` 不带 `v` 前缀；最新一条置顶为 `releases[0]` 并可使用 `"最新"` 标签，原顶条改为对应分类标签）。`tests/test_core.py` 会校验 `len(releases) >= 5` 且 `releases[0]["version"] == __version__`；部署后需确认 `/api/changelog` 与 `/_login/assets/changelog.json` 均返回 `200` 且版本一致。
- **公开脱敏红线**：`/_login/assets/changelog.json` 无需登录即可公开访问，严禁在 `title` 或 `highlights` 中写入密钥、API Key、密码、OpenID、Token、真实服务器 IP、私密账号或敏感本地路径。
- **面向他人部署与二次开发**：其他使用者让 Agent 帮忙部署或二次迭代时，应直接保留既有时间线并在顶部继续追加自身改动的新版本记录，无需也不得另起空文件替换。
- 凡新增用户可感知的运行状态或配置项（如模型路由、护栏、时空自知），应同步评估并在 WebUI 控制台提供对应展示或配置入口。
- 下线或删除配置项/UI 特性时，必须全仓检索 `index.html`、`app.js`、`pet.js`、`styles.css`，同步清理残留文案、未使用样式与旧版 `??` 默认兜底值。

## 6. 公开仓库红线
- 本仓库为**公开仓库**，严禁提交 `.env`、`runtime/`（含 SQLite 数据库与 `settings.json`）、`/etc/dafeiyu-web-auth.json`、任何密钥/AppSecret/OpenID/私密域名账号或服务器真实 IP。
- 如生产环境的表情包库新增图片或修改了情绪标签/场景元数据，发布代码前应通过 `scripts/export_sticker_manifest.py` 只读导出刷新 `data/stickers_manifest.json`（禁止直接提交 `runtime/dafeiyu_lite.sqlite3`）。
- 新增或升级动图表情包时，必须保持真实多帧动图（禁止压成静态图），单文件控制在 `≤ 3.8 MB`（同时兼容 QQ 10 MB 与 `gemini-embedding-2` 4 MB `inlineData` 上限），静态图原位升级动图后需删除旧文件、清除旧 `sticker_vectors` 行并重建向量索引。

## 7. 按功能拆分提交与多仓库分批推送规范
- **单一功能原子提交**：除向个人主仓（`origin/main`）同步外，项目功能还需要按功能模块分批推送或提 PR 至外部/合作仓库。今后每次迭代**严禁将多个彼此独立的功能域混入同一个 Commit**（例如记忆引擎改动与历史弹窗 UI 重构必须分拆为独立提交），确保每个提交/分支职责单一、可独立审查与回溯。
- **不改写已推送 `main` 历史**：个人主仓 `origin/main` 保持线性演进，严禁为拆分历史而对已推送的 `main` 执行 `force-push`。
- **本地分批同步分支命名与校验**：对外分批同步时，统一在本地按功能域与依赖顺序创建 `sync/<两位序号>-<功能简称>` 独立分支（如 `sync/01-vector-engine`、`sync/04-chat-history-and-media`、`sync/06-memory-tiers-mythos-opus-sonnet`）；推送外部仓库前须确认每个分支树状态干净、符合本文件第 6 节公开脱敏红线，并通过对应模块单元测试与前端 CSP/DOM 检查。

## 8. 双仓库同步与更新界面（强制）

- 主仓库是 [lijial74-sudo/-](https://github.com/lijial74-sudo/-.git)，以该仓库 main 分支的代码功能为准。同步仓库是 [Zuo-yan/dafeiyu-lite](https://github.com/Zuo-yan/dafeiyu-lite.git)。不同机器上的 origin、upstream 可能指向不同地址，每次必须先核对实际 URL 和目标分支。第 7 节的“个人主仓”均指这里明确指定的主仓库。
- 每次新增功能、修改现有功能或发布新版本，都必须同步提交并推送至主仓库 main，同时同步另一仓库的公共功能和版本。先拉取并核对主仓最新代码，保留主仓专属功能、配置边界与网页视觉效果，不能用同步仓整树覆盖主仓。Zuo-yan 版保留自己的界面。遇到功能冲突优先保留主仓行为，不能确定时先列出差异，不得静默丢弃定制。
- 每项新功能或用户可感知的改动，必须在同一轮更新控制台「系统更新 → 更新记录」。按第 5 节维护 dafeiyu_lite/web_assets/changelog.json 与其余版本字段，用中文写清做了什么、使用入口和影响，必要时标明默认开关与适用版本。保留历史，不得只写在 Git 提交、README 或交接报告里。完成后核对控制台与登录页两处更新记录的版本和内容。
- 推送后重新抓取两个远端 main 并与主仓对照，核验远端提交、版本号、公共功能、更新记录、关键测试和允许保留的差异。提交哈希可因各自样式和专属功能而不同。若无写权限、分支受保护或版本冲突，明确报告未同步部分，不得将本地提交或待合并 PR 当作同步完成。禁止强制改写历史，禁止提交凭据、聊天记录和生产运行数据。
- 服务器上的功能修复同样遵守上述规则。先将可公开的源码变更带回受控开发分支审核和测试，禁止直接上传生产目录。部署需按用户授权范围执行，部署后核对实际运行版本与主仓功能。
