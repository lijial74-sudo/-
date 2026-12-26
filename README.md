# 大肥鱼轻量单服务版 (`dafeiyu-lite`)

- **当前版本**：`0.40.0`
- **默认主后端与模型**：`agy_acp` / `gemini-4-neon-low`（支持在 WebUI 运行时热切换 `Google AI Plan` 与 `OpenAI GPT Plan`）
- **内置控制台**：`http://127.0.0.1:18080/`（默认仅监听本机回环，通过 SSH 隧道或可选 Caddy Unix Socket 鉴权代理访问）

本项目围绕 QQ 官方机器人接口的能力边界设计，聚焦单服务轻量常驻：内置短期上下文与话题边界控制、SQLite FTS5 相关性记忆检索与纠错、双向引用消息还原、30 秒同群同人图文聚合、48 张「大肥鱼专属」静/动图表情包库以及本地集成的「肥鱼海屿手账」二次元萌系手账风 WebUI 控制台。

---

## 1. 核心能力 (`v0.40.0`)

1. **双官方协议后端运行时热切换（Google AI Plan / OpenAI GPT Plan）**：
   - `agy_acp`（Google AI Plan · 官方 `agy acp --stdio`）：动态发现并按家族分组展示 Gemini 4（Neon / Carbon / Hydrogen）与 Claude 5.5（Sonnet / Opus）模型，自动过滤 Orchestrator 调度模型，支持三级容灾模型路由保护（按池配额跳过 + 熔断冷却 + 控制面超时进程自愈重启 + 推理超时即时 cancel 交棒），同屏展示 Gemini 与 Claude & GPT 双池订阅配额及重置倒计时；
   - `codex_app_server`（OpenAI GPT Plan · 官方 `codex app-server --stdio`）：单常驻进程复用额度查询与对话。
2. **专属表情包库与开箱即用种子清单（含 GIF / WebP 动图）**：
   - 内置 `data/stickers/` 表情包图片资产与 `data/stickers_manifest.json` 元数据种子清单；
   - 首次启动时由 `dafeiyu_lite/sticker_seed.py` 幂等导入至 SQLite FTS5 索引（仅补充缺失别名，绝不覆盖你在 WebUI 中修改过的标签与启停状态），支持按对话语境检索、最近轮次防复读冷却及 QQ 官方 `file_type=1` 富媒体直发。
3. **内置可定制 WebUI（`http://127.0.0.1:18080/`）**：
   - 「Google Workspace / Gemini M3 官方工作台」界面（参考 Apache-2.0 协议开源项目 [`material-components/material-web`](https://github.com/material-components/material-web)，浅色 `#F0F4F9` 外壳嵌 `#FFFFFF` 圆角画布 / 深色 `#131314` 外壳嵌 `#1B1C1D` 画布，Google 官方蓝 `#0B57D0` / 天蓝激活胶囊 `#C2E7FF`，配备可折叠左侧导航抽屉、顶栏居中宽药丸搜索栏、Google 四色环头像与三态深浅色零闪烁切换），集成 33 段透明背景 VP9 动作动画（精选自 MIT 协议开源项目 [`PC2005-cloud/dsh-pet`](https://github.com/PC2005-cloud/dsh-pet)，详见 `dafeiyu_lite/web_assets/pet/CREDITS.md`），采用 A/B 双 `<video>` 零闪烁无缝缓冲驱动「潮汐小岛上的大肥鱼」活体桌宠（踏浪出游、跳回小岛、8 种即兴表演动作、连戳情绪升级链、三段式睡眠状态机、配额档位钱袋联动、过阻尼弹簧拖拽与速度倾斜抛掷、右键快捷互动菜单及 Safari/WebKit 自动静态降级防黑底）；
   - 公网控制台登录页（`/_login`）采用「海屿晴空手账绘本风」全屏 2D 交互场景（支持桌面端/移动端 RPG 跟随镜头、左侧清泉池与右侧鲜奶池双液体区分舀取、古井干/半/满及奶蓝混色状态、伴随悬浮木桶与南北双朝向倒水、服务端 `LOGIN_ROUTES` 白名单分支路由、Flow Music 生成的传送短音效以及清透海蓝/奶白双主题暗道过场，同时完整保留原生表单降级与严格 `scrypt` / `__Host-dafeiyu-session` 安全鉴权）；
   - 精准本地托管 Claude / OpenAI / Gemini 御三家品牌图标、执勤手账护栏摘要卡、双地时空同步与同心双环配额仪表盘；
   - 新增独立主导航页**「认知与印象」**：进入该页时大肥鱼活体桌宠无缝放大进驻中央海屿光晕大舞台（自动隐藏随行小岛防重影），四周环绕展示大肥鱼当前心情、羁绊称号、双地实时天气与基于长期记忆定期/一键生成的第一人称手账印象及关键词标签；支持「主人档案与详细住址」单一数据源（一次填写自动联动同步「时空自知」与「实时天气」拓展并支持大肥鱼所在地天气感知）、高德地图 & Google Maps 双渠道 API（纯 Python GCJ-02 ⇄ WGS-84 互转、精准坐标解析及**硬性仅限主人私聊**的周边美食/商家与通勤路线查询，群聊绝对屏蔽详细门牌），并内置粘人度/吐槽度/温柔度滑块、回复详略与作息提醒边界等性格调教面板；
   - 控制台信息架构清晰分层：**运行总览**聚焦状态观测、双地时空与双池配额；独立**模型与接口**模块采用页内三段子标签（主模型与容灾路由 / 决策与联网 / API 接入凭据）一站式收拢模型调度、容灾拓扑、Gemini Decision 2 极简质检与 **Google AI Studio / Google Cloud Vertex AI** 双渠道 API Key 管理；独立**拓展功能与连接**模块（随开源仓库内置，核心零预装按需安装、默认本地仓库优先秒装 + SHA-256 校验，支持自定义 `.zip`/HTTPS URL 导入；首批可选拓展涵盖「实时天气与空气质量」接入开源全球「国家 → 省/州 → 市 → 区/县」四级联动行政区划及跟随「时空自知」地点、「萌娘百科 & 中文维基百科」双源查梗与富媒体直发配图、「Bilibili（B站）」视频链接预解析/查热门及通用纯 Python 二维码扫码登录、「Steam 游戏状态与商店」免 Key 查价/折扣/实时在线人数/发封面及配 Key 实时在玩/游戏库/成就进度；内置三级隐私/主人写权限门控、通用实时播放接收口与 QQ 出站外链自动脱敏防拦截）；**合规与护栏**回归纯合规、限流熔断、上下文调优与双地时区；主导航与公网登录页同步内置「更新记录」手账时间线；
   - 长期记忆升级为 **全自动 Mythos（核心常驻，12 槽上限）/ Opus（长期主力）/ Sonnet（日常小细节）三级分级评分体系**（写入时即自动分类落位、后台每 72 小时自动巡检未分类或到期作用域，用户在控制台手动调整过的条目自动加锁防 AI 覆写，并保留「立即重算分级」按需触发与巡检状态徽章；同时支持 1~10 重要度评分、主语归属加权、独立 Sonnet 细节召回配额、35 天温和时间衰减与跨天回忆 ≥ 3 次自动晋升 Opus），叠加 **多模态向量（`gemini-embedding-2` 768 维 SQLite BLOB + `math.sumprod`）一箭三雕（L2 记忆 RRF 混合粗排 + L3 历史情景回忆 + 表情包图/文多模态排序）+ 长寿命 ACP 热窗口增量瘦身 + 超限向量聚类定期整理归纳（严密保护 Mythos 核心档案、软归档留痕一键撤销）**；已移除模型 10% 百分比强制配额熔断，仅在 0% 耗尽时优先跨池容灾。
   - 「记忆与上下文」保留最近 35 条轻量预览（不影响后端模型上下文窗口），配备宽屏双栏**历史聊天记录**浏览器弹窗（桌面/宽屏平板左侧检索与统计侧栏 + 右侧宽敞双边对话流，移动端自动堆叠，支持游标分页、关键词检索）、入站用户图片安全归档（`runtime/turn_media/`，512 MiB 上限按最旧自动淘汰）以及图片/表情包缩略图与灯箱大图预览。
4. **严格个人合规护栏（`strict_tos_mode = true`）与时空自知**：
   - 仅驱动未修改官方二进制，绝不提取/反代 OAuth Token；WebUI 默认仅监听 `127.0.0.1`，公网反代需开启 scrypt 会话鉴权、同源写保护与请求频控（已登录会话可正常使用网页试聊沙箱）；
   - 开启 `strict_tos_mode` 时，私聊与群聊 `@` 硬性仅响应已绑定主人账号；
   - 每轮按双方所在时区计算当地时间和时差，自动处理夏令时。支持公历、农历节日和自定义纪念日，默认在当天主人发来消息时自然祝贺，按日防重。

### 陪伴日历、记忆与心情

打开 **认知与印象 → 大肥鱼的此刻生活 → 日期与会话设置**。只有私聊时显示「陪伴日期设置」，不需要配置群聊。

- **相识天数**从已绑定主人第一次发来 QQ 消息算起，当天是第 1 天。网页试聊、机器人主动问候和其他群友不计入。可以直接确认，或先校正一次再确认。点「确认并锁定」并通过二次确认后，界面、设置接口和备份导入都无法再修改本机已锁定的日期。
- **鱼龄**从首次上线算起。旧库用最早保留的 QQ 记录估算，可以单独校准上线日期。两个日期都按主人时区计算。
- **回忆细节**会结合当前话题、近期上下文和长期记忆，在主人私聊中找回相关的旧话。接入 Gemini 后还可以用向量匹配相似说法，由决策模型筛选候选。未接入或接口超时时，仍可使用本地检索。说「这句话别记」可让当轮内容跳过后续回忆，原聊天记录仍保留。
- **记忆和心情有各自的方向开关**。默认允许已绑定群聊影响主人私聊，反向两项都关闭。只有显式允许反向记忆、且主人本人在绑定群中提问时，才可能引用相关私聊细节。群内所有人都能看到回复，开启前请留意隐私。更换主人或绑定群后，新绑定不会继承原来的反向分享权限。
- **群里受委屈后**，鱼可以在主人下次私聊、话题合适时提一次，优先照顾主人当下的情绪。仅处理 QQ 实际下发的事件，默认严格模式只接收已绑定主人的互动，无法读取整个群的聊天历史。

[QQ 官方消息文档](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md)说明，普通机器人主动推送能力已于 2025 年 4 月 21 日停止提供。主动倾诉默认关闭。只有平台另行授权的部署才可设置 `QQ_PROACTIVE_AUTHORIZED=true` 并在控制台启用相应功能，本地开关无法授予平台权限。

详见 [v0.27.0 检查记录和模型联调方法](docs/review-v0.27.0.md)。

---

## 2. 目录结构

```text
dafeiyu-lite/
├── dafeiyu_lite/          # 核心包（QQ 网关、RuntimeHub、WebUI、鉴权、双后端适配器、时空与表情包种子）
│   ├── backends/          # agy_acp / codex_app_server
│   └── web_assets/        # 零外链原生 HTML / CSS / JS 与透明 WebM 桌宠动画（严格 CSP 兼容）
├── data/
│   ├── persona_v2.md      # 极简人设（< 1500 字节，运行时态信息每轮动态注入）
│   ├── group_reply_schema.json
│   ├── stickers/          # 大肥鱼专属静/动图表情包文件
│   └── stickers_manifest.json  # 非隐私表情包元数据种子清单
├── deploy/
│   ├── install.sh         # Ubuntu/Debian 一键幂等部署脚本
│   ├── systemd/           # systemd 服务模板、内存护栏 drop-in 与 Caddy Unix Socket 代理
│   └── caddy/             # Caddy 公网严格 CSP + 鉴权反代配置示例
├── scripts/               # 工具脚本（本地运行、表情包清单导出、公网密码文件生成等）
├── tests/                 # 离线单元测试套件
├── DEPLOY.md              # 完整服务器复刻与运维验收指南
├── AGENTS.md              # 工程红线与公开仓库规范
├── .env.example           # 环境变量模板（零真实凭据）
└── requirements.txt       # Python 依赖（qq-botpy / aiohttp）
```

---

## 3. 快速开始

### 3.1 服务器部署（推荐）
完整从零复刻步骤、OpenID 获取、公网 Caddy 鉴权与内存护栏排障，请直接阅读 **[DEPLOY.md](DEPLOY.md)**：

```bash
git clone https://github.com/Zuo-yan/dafeiyu-lite.git
cd dafeiyu-lite
sudo bash deploy/install.sh
```

### 3.2 本地调试（Windows PowerShell）

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
Copy-Item .env.example .env
# 编辑 .env 填入 QQ_APP_ID / QQ_APP_SECRET 与 OpenID 后启动
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_local.ps1
```

### 3.3 离线单元测试与表情包清单维护

```bash
# 运行离线单元测试（历史导入用例自动生成临时数据）
python -m unittest discover -s tests -v

# 扫码会话回归测试（Node.js 18+，无需安装 npm 依赖）
node --test tests/qr_sessions.test.cjs

# 若你在生产环境调整了表情包标签/新增了表情包，可只读导出刷新种子清单：
python scripts/export_sticker_manifest.py runtime/dafeiyu_lite.sqlite3 > data/stickers_manifest.json
```

---

### 3.4 控制台与 Spotify

按 Ctrl + K 或 ⌘ + K 搜索页面，也可以点击顶部放大镜。电脑从顶部进入「拓展」，手机从底部进入「拓展」，在「发现拓展」里安装 Spotify，打开接入教程。点击右上角头像可查看运行状态和漫步开关。

1. 在 [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) 创建 Web API 应用并登记回调地址 `http://127.0.0.1:43819/callback`。开发模式需确保使用的账号获准访问应用。
2. 在详细设置中保存 Client ID，可选填有编辑权限的默认歌单链接。点击「生成 Spotify 授权链接」，再前往 Spotify 同意授权。采用 OAuth 2.0 PKCE，无需 Client Secret。
3. 回调使用浏览器所在设备的回环地址，无需开放服务器端口。即使页面显示无法连接，也请复制地址栏完整网址，在 5 分钟内仅粘贴回自己的控制台，点击「完成绑定」和「测试连通」。请勿将回调网址发给别人。
4. 在主人私聊中试试「Spotify 正在放什么」「最近常听什么」「暂停 Spotify」「收藏当前歌曲」「把这首加入默认歌单」。遥控需要 Premium 和活跃播放设备。插件只读取元数据并调用官方遥控接口。

播放信息可进入对话上下文和推理记录，群聊读取默认关闭。打开后群内可查询播放和收听记录。刷新凭据保存在运行目录的独立凭据文件中，访问令牌只驻留内存。更换 Client ID 会清除旧绑定。要断开连接，请清除凭据并在 [Spotify 应用管理](https://www.spotify.com/account/apps/) 撤销权限。网络需可访问 `accounts.spotify.com` 与 `api.spotify.com`。

---

## 4. 此前双后端 10 场景 A/B 对照基线 (`v0.1.1`)

完整逐场景回复对照见 [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md)：

| 后端 | 模型 | 成功数 | 断言通过 | P50 耗时 | P95 耗时 |
|---|---|---:|---:|---:|---:|
| `agy_acp` | `gemini-4-neon-low` | 10/10 | 10/10 | 9346 ms | 10751 ms |
| `codex_app_server` | `codex(low)` | 10/10 | 10/10 | 7028 ms | 10566 ms |
