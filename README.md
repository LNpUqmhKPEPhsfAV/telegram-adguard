# AdGuard — Telegram 群广告管理 Bot

基于 **python-telegram-bot + DeepSeek/OpenAI 兼容接口 + FastAPI + SQLite** 的群广告治理工具。先本地预过滤，只把可疑消息送给模型；命中后删消息、累计 strikes、禁言/封禁，并把广告样本写入账号池，供后续入群拦截。所有删除与处置都留日志，误杀可在 WebUI 或 `/restore` 一键恢复并回喂样本。

> 本仓库是可部署的 MVP+：文本预过滤、模型判断、删除/处罚、账号池、白名单、新成员观察期、转发/频道马甲、图片与入群简介检查、管理命令、WebUI、Docker Compose 与 Nginx 反代示例均已实现。**尚未在真实 Telegram 群、真实模型 API 或 Docker 主机上做过端到端联调**，上线前请先按[上线前验证](#上线前验证)在小号测试群试运行。

---

## 功能一览

| 模块 | 行为 |
|---|---|
| 本地预过滤 | 关键词、链接、邮箱、手机号、QQ/Telegram 联系方式、@、价格/收益数字、emoji 密度、零宽字符、全角/同形字、常见谐音/拆字变体；正常闲聊直接跳过模型 |
| 模型判断 | OpenAI 兼容 `chat/completions`；提示词要求返回 `{"is_ad": bool, "score": 0–1, "reason": str, "category": str}`；只认 `is_ad=true` 且 `score >= threshold` |
| 结果缓存 | 文本与图片结果写入 SQLite；key 含模型、提示词版本、strict、文案与最近误杀反馈；相同内容不重复计费 |
| 处置 | 删除命中消息；同一成员在同一群累计 strikes，达到 `mute_after_strikes` 禁言、达到 `ban_after_strikes` 封禁；频道马甲封禁 sender_chat |
| 账号池 | 命中后记录 user ID、用户名、广告样本、分类、分数、次数、最近命中与过期时间；新成员入群、入群申请先查池；过期由后台清理 |
| 白名单与申诉 | 群内 `/whitelist`、`/unban`，或 WebUI 手动解封/加白；支持全局或按群范围、到期时间 |
| 误杀恢复 | WebUI 日志页或 `/restore <日志ID>`：重发原消息（文字/图片）、解除禁言/封禁、回滚 strike 与账号池计数、把原文写入误杀样本，并用于后续模型提示 |
| 观察期 | 新成员入群后的前 `new_member_messages` 条消息 **或** 前 `new_member_hours` 小时内严查（两者任一满足即可）；老成员放宽 |
| 转发/频道马甲 | 使用 `sender_chat` 作为处置对象；转发、频道身份消息强制送审；频道命中封禁 sender_chat |
| 图片 | 可选视觉模型；按 `image_scan_mode` 对可疑/全部图片送审，识别二维码、广告图等；无视觉模型时跳过图片，不影响文字链路 |
| 入群资料 | 启用入群申请（Join Request）时，检查可见的申请简介 `bio`，并尝试用视觉模型检查头像；命中则拒绝入群申请并记日志/样本 |
| 管理命令 | `/ban` `/unban` `/whitelist` `/restore` `/stats` `/help`，仅群管理员可用 |
| WebUI | 管理员密码或 Telegram 一次性登录码；CSRF 防护与 HttpOnly + SameSite=Lax 会话 Cookie；概览图表、拦截日志与筛选、一键恢复、账号池与解封、白名单、设置、工单中心、自定义规则/模拟、多供应商 AI 路由、群组授权、审计和备份 |
| 多租户权限 | 超级管理员管理全局与各群；群主授权委托管理员按群与权限操作日志/恢复/设置/规则/白名单/工单；普通 Telegram 用户仅提交、查看和回复自己的工单 |
| AI 工单 | Telegram 或 WebUI 创建工单、分类/优先级/状态流转、回复、内部备注；管理员选择性 AI 初筛仅辅助定位，不自动审批、降级或改变可见范围；可配置告警通知 |
| 扩展与审计 | 自定义关键词/正则只参与本地预过滤；模拟页评估而不调用模型或执行处置；管理操作审计页、超级管理员下载 SQLite 在线备份 |
| 部署 | Docker Compose 单容器同时运行 Bot 与 WebUI，共享 SQLite 数据卷；环境变量配置；Nginx/Caddy HTTPS 反代示例 |

---

## 架构

```text
Telegram 群
   │  long polling                     浏览器 / HTTPS 反代
   ▼                                         │
adguard 容器（同一进程，python -m app.service）
   ├─ python-telegram-bot：预过滤 / AI 审核 / 删消息 / 处罚 / 管理命令
   ├─ FastAPI + Jinja2 + Chart.js：登录 / 概览 / 日志 / 设置 / 工单 / 审计
   └─ 共用 app/repository.py → SQLite (WAL)，命名卷 adguard_data
```

- `app/service.py`：启动 Bot 和 WebUI；`app/runtime.py`：管理共进程启动、就绪与有序退出。
- `app/bot.py`：装配 Telegram 事件处理；`app/bot_moderation.py`：消息审核、图片与入群简介检查；`app/bot_runtime.py`：运行时类型与共享辅助；`app/bot_admin.py`：管理命令与设置面板；`app/bot_tickets.py`：工单命令。
- `app/prefilter.py`、`app/normalize.py`：本地判定与归一化；`app/ai.py`：模型调用、JSON 解析与缓存；`app/admin_actions.py`：恢复/解封的 Telegram 与 DB 联动。
- `app/repository.py`：稳定的 `Database` 仓储门面，实现按领域拆分到 `app/storage/`；`app/webui.py`：FastAPI 应用装配、会话、CSRF 与模板辅助；`app/web_routes/`：按领域注册的 Web 路由；`app/web_support.py`：Web 共享常量与分页/格式化辅助。
- `app/tickets.py`、`app/ticket_alerts.py`：工单与告警；`app/crypto.py`：AI 供应商密钥加密。
- 文本模型默认 `AI_BASE_URL=https://api.deepseek.com`、`AI_MODEL=deepseek-chat`，改这两个即可换任意 OpenAI 兼容服务。
- **bot 使用 long polling，不需要公网 webhook。** WebUI 默认只监听宿主机 `127.0.0.1:${WEBUI_BIND_PORT:-8080}`，通过 Nginx 暴露 HTTPS。

---

## 快速开始（VPS / Docker Compose）

前置：一台可运行 Docker Engine + Compose v2 的 Linux 主机；Telegram bot；模型 API key。

### 1. 准备 Telegram Bot

1. 向 [@BotFather](https://t.me/BotFather) 发送 `/newbot`，保存 `BOT_TOKEN`。
2. 把 bot 拉进群，并设为**管理员**。至少授予：
   - **删除消息**（删广告、恢复时不依赖此项但日常需要）
   - **封禁用户**
   - **限制成员**（禁言）
   - 若使用入群申请：**邀请用户**（接收/拒绝 join request）
   - 可选：**删除并封禁** 用于直接封禁频道身份（`banChatSenderChat` 需要对应管理员权限）
3. **隐私模式**：bot 作为群管理员才会收到全部普通群消息；如果取消管理员或关闭隐私模式，普通消息会收不到，预过滤不会生效。请保持管理员身份。
4. 把 bot 加入群后，在群里发一条消息，并在群里执行 `/stats` 或 `/help` 验证已连接。只有**当前群管理员**能使用管理命令。

> 群内匿名管理员消息与关联频道自动转发会被跳过，避免误伤群自身；以频道身份发言的普通成员/频道、非自动转发的广告帖仍会送审。

### 2. 配置环境变量

```bash
git clone <your-repo> telegram-adguard && cd telegram-adguard
cp .env.example .env
# 编辑 .env：至少设置 WEBUI_PASSWORD、WEBUI_SECRET_KEY；BOT_TOKEN、AI_API_KEY 可先留空或保留占位符，启动后在 WebUI 填写
openssl rand -hex 32     # 生成 WEBUI_SECRET_KEY
```

`.env` 已被 git 忽略。**不要把真实 token 提交到仓库。** 全部变量与默认值见 [.env.example](.env.example)，关键项：

| 变量 | 说明 |
|---|---|
| `BOT_TOKEN` | BotFather 的 token。可留空或保留占位符，启动后在 WebUI「接口与模型」填写 |
| `AI_API_KEY` / `AI_BASE_URL` / `AI_MODEL` | 文本模型密钥、地址、模型名。也可在 WebUI「接口与模型」填写，保存后立即用于后续调用 |
| `AI_TIMEOUT_SECONDS` / `AI_JSON_MODE` | 请求超时；JSON mode 遇 400 会自动去掉 `response_format` 重试一次 |
| `AI_VISION_MODEL` | 视觉模型名；**留空即关闭图片/头像识别**。`AI_VISION_BASE_URL`、`AI_VISION_API_KEY` 留空时回退到文本模型配置 |
| `AI_VISION_TIMEOUT_SECONDS` / `VISION_MAX_IMAGE_BYTES` | 视觉超时与图片大小上限 |
| `DATABASE_PATH` | SQLite 路径；compose 内固定为 `/app/data/adguard.db` |
| `ALERT_ENABLED` / `TICKET_AUTO_AI_REVIEW` | 初始告警开关与新工单自动 AI 初筛开关（随后以各群设置为准） |
| `SUPER_ADMIN_IDS` | 可选逗号分隔 Telegram 数字 ID；这些用户使用 `/login` 登录码后获得超级管理员权限 |
| `TIMEZONE` | 统计“今日”的时区，默认 `Asia/Shanghai` |
| `THRESHOLD` | 判定阈值，默认 `0.75`，范围 0.50–0.99 |
| `AI_ENABLED` / `PREFILTER_ENABLED` | 是否调用模型 / 是否启用预过滤。`AI_ENABLED=false` 时不调用模型，但账号池命中仍会处置 |
| `IMAGE_SCAN_MODE` | `suspicious`（默认）/ `all` / `off` |
| `PROFILE_CHECK_ENABLED` | 入群申请简介/头像检查开关 |
| `CACHE_TTL_MINUTES` / `VISION_CACHE_TTL_MINUTES` | 文本/视觉结果缓存时长（分钟） |
| `MUTE_AFTER_STRIKES` / `BAN_AFTER_STRIKES` / `MUTE_MINUTES` | 禁言/封禁阈值与禁言时长 |
| `NEW_MEMBER_HOURS` / `NEW_MEMBER_MESSAGES` | 新成员观察期：入群前 N 条消息或前 N 小时严查（任一满足） |
| `POOL_TTL_DAYS` / `APPEAL_WHITELIST_DAYS` | 账号池保留天数；解封时默认加白天数 |
| `WEBUI_USERNAME` / `WEBUI_PASSWORD` | 后台登录账号密码（必须在 `.env` 设置） |
| `WEBUI_SECRET_KEY` | 会话签名密钥，至少 16 字符，建议 32 字节随机 hex。也用于加密 WebUI 里保存的 token/API key；设置后不要随意更换 |
| `WEBUI_SESSION_HOURS` / `WEBUI_COOKIE_SECURE` | 会话时长；HTTPS 反代后设为 `true` |
| `WEBUI_HOST` / `WEBUI_PORT` / `WEBUI_BIND_PORT` | 容器内监听地址/端口、宿主机回环发布端口（仅 compose） |

> **重要**：`THRESHOLD`、`AI_ENABLED` 等“判定/处置/观察期”环境变量只在**首次启动时**写入数据库默认值。之后请在 WebUI「设置」页修改，**改了 `.env` 不会覆盖已存在的数据库设置**。WebUI 设置保存后从下一条消息起生效。
>
> **密钥也可以在 WebUI 配置**：`BOT_TOKEN`、`AI_API_KEY`、`AI_BASE_URL`、`AI_MODEL` 都可以在登录后的「接口与模型」页填写（超管可见）。首次部署只需先设置 `WEBUI_USERNAME`、`WEBUI_PASSWORD`、`WEBUI_SECRET_KEY` 即可启动；即使 Bot token 尚未填写，WebUI 和登录页也可正常使用。密钥加密后存入 SQLite，页面只显示末 4 位；保存后立即生效，**无需重启容器**，更换 Bot token 时后台会自动重启 Telegram 轮询，失败会在页面显示并每 10 秒重试。WebUI 保存的连接值会覆盖同名环境变量。`DATABASE_PATH`、`WEBUI_*`、`AI_VISION_*` 等其余基础设施变量仍从环境读取，修改后需重启容器。

### 3. 启动

```bash
docker compose up -d --build --remove-orphans
docker compose ps
docker compose logs -f adguard   # Ctrl-C 退出日志查看，不会停止容器
docker compose ps                # 一个 adguard 服务
curl -fsS http://127.0.0.1:8080/health
```

- Compose 仅定义一个 `adguard` 服务：同一个镜像和进程运行 Telegram 轮询与 FastAPI，共用命名卷 `adguard_data` 的文件路径；SQLite 开启 WAL。从旧双容器版升级请用上面的 `--remove-orphans`：它会清理旧的 `bot`、`webui` 容器并释放 8080 端口，但不会删除同一个 `telegram-adguard_adguard_data` 卷。**不要加 `-v`**；也可先 `docker compose down`（不带 `-v`）再重新启动，会有短暂停机。
- WebUI 健康检查：统一入口会先启动 WebUI 并托管 Bot。`GET /health` 返回 `200` 和当前 Bot 状态（例如 `{"status":"ok","service":"adguard","bot":"running"}`）；缺少 token 时为 `bot: "unconfigured"`，无效 token 时为 `bot: "error"`，此时 WebUI 仍可登录修改配置。服务停止退出时返回 `503`；WebUI 自身启动失败或退出时由 Compose 重启（不要求登录，不暴露敏感信息）。
- 仅需重新构建：`docker compose up -d --build`；更新代码后同样执行。
- 停止：`docker compose down`（保留数据卷）。**`docker compose down -v` 会删除数据卷和全部数据，慎用。**

### 4. 登录 WebUI

WebUI 默认只绑定 VPS 的回环地址，不能直接从公网打开；本地调试请用 SSH 隧道，例如：

```bash
ssh -L 8080:127.0.0.1:8080 user@your-vps
# 本地浏览器打开 http://127.0.0.1:8080
```

生产环境建议按下一节配置 Nginx/Caddy HTTPS。管理员可用 `.env` 中的 `WEBUI_USERNAME` / `WEBUI_PASSWORD` 登录；其他使用者在私聊 bot 发送 `/login`，用 5 分钟内有效、仅用一次的 8 位登录码登录。`SUPER_ADMIN_IDS` 中的 Telegram 用户也是超管。

群主在群内发送 `/grant [数字用户ID] [权限，逗号分隔]` 授权本群 WebUI 管理权限，省略参数时授权自己；`/revoke <用户ID>` 撤销，`/grants` 查看。权限值为 `logs` / `restore` / `settings` / `rules` / `whitelist` / `stats` / `tickets`，也可在超管的 WebUI「群组授权」页配置或撤销。普通成员只能查看和提交自己的工单；委托管理员仅能访问被授权的群组与权限；AI 路由、授权、账号池、审计与备份仅限超管。`/grant` 是 WebUI 委托权限，不替代 Telegram 群内的管理员命令权限。

页面：
- **概览**：今日拦截/删除/恢复、趋势图、分类占比。
- **拦截日志**：按群、日期、分类、是否已恢复、关键词筛选；展开原文/归一化文本/模型理由/预过滤理由/分数；对误杀点「恢复」。
- **账号池**：查看样本与命中次数；「解封/释放」会尝试在各已知群解除禁言/封禁、清 strikes 与池记录，并按填写的天数加白。
- **白名单**：按用户/频道 ID 或已知群添加；可设永久或到期时间；白名单只豁免后续消息，不自动解除已有处罚。
- **设置**：阈值、AI/预过滤开关、图片模式、观察期、缓存、strikes 阈值、禁言分钟、池 TTL、解封加白天数、告警和新工单 AI 初筛；支持默认设置与按群覆盖、恢复继承。
- **接口与模型**：超管在 WebUI 填写或更换 `BOT_TOKEN`、`AI_API_KEY`、`AI_BASE_URL`、`AI_MODEL`；查看 Bot 运行状态、来源和密钥末 4 位，保存后即时生效，无需编辑 `.env` 或重启容器。
- **工单**：用户与委托管理员看到工单中心；按状态/分类/质量筛选，创建工单、回复、内部备注、状态流转与按需 AI 初筛。
- **规则与模拟**：范围（全局或指定群）内的自定义关键词（`|` 分隔）或 Python 正则、风险权重和开关；仅增加预过滤风险分，不直接处罚。模拟页评估，不删除/处罚，也不调用真实模型，用于校准误伤。
- **AI 路由**：超管添加 OpenAI 兼容供应商，为文本/视觉配置模型名、启用状态、优先级，失败回退到其他已启用路由及环境变量默认配置。Key 使用 `WEBUI_SECRET_KEY` 派生密钥加密入库，页面只显示末 4 位；更换会话密钥后旧供应商 Key 不能解密，需重新录入。请使用独立的加密备份保护数据库和会话密钥。
- **审计与备份**：超管查看管理操作审计，在线下载 SQLite 备份。

所有写操作都有 CSRF token；恢复日志采用“先成功重发原消息，再解除处罚并回滚数据库”的顺序，重发失败时不会把日志标记为已恢复。解除处罚失败时仍会回滚数据库并在页面提示，必要时用 `/unban` 手动处理。

---

## 管理命令（群管理员）

| 命令 | 作用 |
|---|---|
| `/help` | 显示命令说明 |
| `/ban [用户ID或@username] [原因]` | 封禁用户；也可**回复目标消息**后 `/ban 原因`；目标为频道马甲时封禁频道 |
| `/unban [用户ID或@username] [加白天数] [原因]` | 解除封禁/禁言、清 strikes 与账号池、可按天数临时加白；`0` 表示不加白 |
| `/whitelist [用户ID或@username] [天数|0=永久] [原因]` | 加入当前群白名单；可回复目标消息后使用 |
| `/restore <日志ID>` | 误杀一键恢复：重发消息、解除处罚、回滚计数、回喂误杀样本。日志 ID 在 WebUI 日志页可见 |
| `/stats` | 当前群今日与近 7 日统计 |
| `/ticket 标题 \| 正文` | 群内提交工单；`/ticket <ID>` 查进度，`/ticket reply <ID> 内容` 追加回复 |
| `/tickets` / `/reply <ID> 内容` | 查看自己/获授权群的工单；有对应权限的管理员回复工单，通知申请人 |
| `/id` / `/login` / `/panel` | `/id` 查看群/用户 ID；私聊 bot 用 `/login` 获取 WebUI 登录码；`/panel` 打开群设置面板 |
| `/grant` / `/revoke` / `/grants` | 群主管理本群 WebUI 委托授权 |

命令在群内回复结果；非管理员会被忽略/拒绝。群管理员、白名单用户与 bot 自身不进入自动审核。回复消息操作按消息作者或频道发送者定位目标。

---

## 反代示例（Nginx / Caddy + HTTPS）

仓库提供了可直接改域名的 [`deploy/nginx-adguard.conf.example`](deploy/nginx-adguard.conf.example)，核心如下：

```nginx
server {
    listen 80;
    server_name adguard.example.com;
    location /.well-known/acme-challenge/ { root /var/www/certbot; }
    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl http2;
    server_name adguard.example.com;

    ssl_certificate     /etc/letsencrypt/live/adguard.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/adguard.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "";
        client_max_body_size 2m;
    }
}
```

也可使用 Caddy 自动申请/续期 HTTPS 证书；示例见 `deploy/Caddyfile.example`，域名替换为你的域名、`docker compose up -d` 后启动 Caddy 并确保 80/443 可访问。以下为 Nginx 示例步骤（以 Ubuntu + Nginx + certbot 为例）：

1. DNS A/AAAA 记录指向 VPS；`docker-compose.yml` 默认只发布 `127.0.0.1:8080`，公网只能经反代进入。
2. 申请证书（二选一）：`certbot certonly --standalone -d adguard.example.com`（先停 80 占用）或使用 `certbot --nginx`；把示例里的域名与证书路径改对。
3. 复制示例到 `/etc/nginx/sites-available/adguard` 并链接到 `sites-enabled`，`nginx -t && systemctl reload nginx`。
4. `.env` 设置 `WEBUI_COOKIE_SECURE=true`，然后 `docker compose up -d` 重建 adguard（环境变量变更需重建容器）。
5. 防火墙只开放 22/80/443，**不要**把 8080 暴露到公网。

WebUI 自身有登录鉴权、CSRF 校验、安全响应头，以及进程内登录限速：同一 IP + 用户名 5 分钟内最多失败 8 次，超限返回 429，重启后计数清空。面向公网仍建议在 Nginx 加 `limit_req` / fail2ban，或限制来源 IP。

---

## 数据、备份与恢复

- 数据保存在命名卷 `adguard_data`，SQLite 文件 `/app/data/adguard.db`（WAL 模式）。
- **在线备份**（推荐，用 SQLite backup API 保证 WAL 一致性）：

```bash
docker compose exec -T adguard python -c "import sqlite3; s=sqlite3.connect('/app/data/adguard.db'); d=sqlite3.connect('/app/data/adguard-backup.db'); s.backup(d); d.close(); s.close()"
docker compose cp adguard:/app/data/adguard-backup.db ./adguard-backup-$(date +%F).db
```

- 恢复：`docker compose down` 后把备份文件放回数据卷并命名 `adguard.db`（或临时起容器 `docker compose cp ./backup.db adguard:/app/data/adguard.db`），再 `docker compose up -d`。
- 清理过期数据由 bot 后台任务完成（账号池、白名单、AI 缓存）；`/stats` 与 WebUI 只读取现有数据。
- **重置**：`docker compose down -v` 会删除日志、池、白名单与设置，请先备份。

---

## 判定与成本说明

- 正常闲聊在本地被拦掉，不调用模型。默认 `threshold=0.75`，预过滤默认 `suspicious=risk>=2`。
- 观察期内消息更严格：除安全寒暄外一律送模型，并在原因中标注“新成员观察期严查”；转发与频道身份消息强制送审。频道身份消息按 `sender_chat` 识别（Telegram 同时附带的 `Channel_Bot` 伪发送者不会导致被当作 bot 跳过）。
- 新成员消息数只统计新消息，编辑不会重复计数。同一消息的原始发送与编辑并发到达时，只有先取得 600 秒消息认领的处理者会继续，处理结束后释放认领，避免重复处罚。
- 模型返回非法 JSON/缺字段/网络失败时不会删消息；会记录警告并增加 `ai_failures` 指标（WebUI 概览可见），可在日志中排查。
- 相同归一化文本（含模型、strict、反馈样本指纹）在 TTL 内复用缓存；图片按 `file_unique_id`/内容摘要、文案、strict 与反馈指纹缓存。TTL 在 WebUI 设置。
- `AI_ENABLED=false` 时不调用文本/视觉模型；账号池命中仍按本地规则处置。
- 文本模型与视觉模型可分开配置；视觉模型必须支持 OpenAI 兼容的 `image_url` 消息。**DeepSeek 文本模型不能识图**，请配置支持视觉的模型（例如其他兼容网关的视觉模型），否则把 `AI_VISION_MODEL` 留空。
- 每次模型调用都计费，观察期/强制转发与 `IMAGE_SCAN_MODE=all` 会增加调用量；先用小群观察 `model_calls` 与 `ai_failures`。

---

## 上线前验证

本机开发环境已验证：

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows；Linux 用 .venv/bin/python
.venv/Scripts/python -m unittest discover -s tests -v
```

- 70 项 unittest 全部通过（其中 12 项是 Hypothesis 属性/状态机测试，每项会执行多组生成用例）：预过滤/归一化、模型 JSON 解析与缓存（MockTransport）、strikes/账号池/白名单/清理/恢复/日志排序、误杀恢复动作（含并发恢复只重发一次）、WebUI 登录/CSRF/页面筛选/恢复/解封/加白/设置、频道身份 sender_chat 送审、真实 bot 跳过、编辑不重复计数、并发编辑只处罚一次、时区日界、消息认领与过期，以及单进程启动、健康状态、失败传播和有序退出。
- 新增测试覆盖群组/用户权限隔离、工单 AI 初筛不越权与仅切换开关、告警一次性与群开关、加密密钥存储、继承设置不覆盖、正则可选切换与按群/权限校验。
- 新增 `tests/test_properties.py` 用 Hypothesis 验证归一化幂等、预过滤路由不变量、AI 分数边界、截断长度、Bot Token 校验，以及 5 个列表接口的分页归属；有状态测试交替生成多次广告处罚与误杀恢复，检查成员/账号池 strikes 不漂移、不会减成负数、重复恢复不重复回滚。它同时覆盖了本轮修复：分页越界时空页与返回页码不一致、模型分数 `inf`/超大整数导致误判或异常、WebUI/环境对 Bot Token 的判断不一致，以及 `truncate` 在 0/负/短上限时超出长度。
- `python -m compileall -q app tests` 通过。
- 本开发环境**没有 Docker**，因此 `docker compose up` 与镜像构建尚未在本地执行；首次在 VPS 上运行请留意 `docker compose logs -f adguard` 日志。
- **尚未连接真实 Telegram / DeepSeek 做端到端验证。** 建议上线前：
  1. 建测试群 + 测试 bot，给足管理员权限；先设置 `AI_ENABLED=false` 或保持默认并观察 `/stats`。
  2. 用测试账号发送：普通闲聊（不应调用模型）、明显广告（应删）、带链接/谐音/零宽字符的广告、转发/频道马甲消息、新成员入群消息。
  3. 触发一次误杀并在 WebUI 日志页恢复，确认原消息重发、禁言/封禁解除、strikes 与账号池回滚。
  4. 测试 `/ban`、`/unban`、`/whitelist`、`/stats`、`/restore` 及 WebUI 设置保存后的生效情况。
  5. 配置视觉模型后，发送二维码广告图并检查图片/头像/入群简介链路；无视觉模型时确认图片消息不会误删、也不报错。
  6. 配置 HTTPS 反代并设 `WEBUI_COOKIE_SECURE=true`，确认只能通过 HTTPS 登录；验证备份恢复。

### 已知限制

- **图片与简介检查依赖视觉模型/入群申请**：没有视觉模型时仅跳过图片识别（文本仍工作）；简介 `bio` 只在 Telegram 的 Join Request 事件中可见，普通入群（未开入群申请）看不到简介，只做账号池检查；头像检查在入群申请路径中进行。
- 账号池按 user ID 匹配；频道马甲在日志中记录 sender_chat 信息并封禁频道，但池以用户/频道数字 ID 为主。
- 处置失败（如 bot 缺管理员权限）会记录在日志字段与 WebUI 中，不会自动重试删除；请确保权限充足并查看 `delete_ok` / `punishment_ok` / `error`。
- 模型判定存在误报漏报；上线初期建议阈值偏保守并结合恢复功能。自动审核不替代人工管理。
- SQLite WAL 适合这组同进程 Bot 与 WebUI + 低并发访问。同一消息的并发原始/编辑更新由进程内 SQLite 认领表去重（600 秒 TTL），但**不要**启动多个容器副本（Telegram polling 会重复处理更新）。
- 时间过滤使用 UTC 存储字符串；WebUI 展示按 `TIMEZONE` 转换；日志页的按日期筛选基于 UTC 日期；概览的趋势与分类占比按 `TIMEZONE` 的本地日界计算。
- WebUI 使用管理员密码或 Telegram 一次性登录码（不是独立用户密码体系）；委托管理员按群组权限隔离，不能完整替代组织级 SSO。管理员密码无找回；登录限速是单进程内存级（重启清空），公网部署请叠加反代限速、fail2ban 或来源 IP 白名单。
- 日志日期筛选按 UTC 日期；工单 AI 初筛是辅助信息，管理员应确认证据，系统不会因工单 AI 分数自动解封/加白或改变优先级。

---

## 目录结构

```text
telegram-adguard/
├─ app/
│  ├─ __init__.py
│  ├─ bot.py               # Telegram handler 装配与生命周期钩子
│  ├─ bot_moderation.py    # 消息审核、图片与入群简介检查
│  ├─ bot_runtime.py       # 运行时类型与共享辅助
│  ├─ bot_admin.py         # 管理命令、群设置与权限命令
│  ├─ bot_tickets.py       # 工单命令
│  ├─ service.py           # Bot 与 WebUI 的单一启动入口
│  ├─ runtime.py           # 共进程生命周期与退出
│  ├─ prefilter.py         # 本地风险打分
│  ├─ normalize.py         # 全角/零宽/同形字/谐音归一化
│  ├─ ai.py                # OpenAI 兼容文本/视觉调用、解析、缓存
│  ├─ repository.py        # SQLite 仓储门面（Database）
│  ├─ storage/             # 按领域拆分的 SQLite 实现
│  ├─ admin_actions.py     # 误杀恢复、解封/加白的联动操作
│  ├─ config.py            # 环境变量与校验
│  ├─ settings_schema.py   # WebUI 设置项定义
│  ├─ tickets.py           # 工单权限、分类与 AI 初筛
│  ├─ ticket_alerts.py     # 通知管理员
│  ├─ crypto.py            # AI 密钥加密
│  ├─ telegram_api.py      # 直接 Bot API 调用（重发消息、解除处罚）
│  ├─ webui.py             # FastAPI 应用装配、会话/CSRF/模板辅助
│  ├─ web_routes/          # 按领域拆分的 FastAPI 路由
│  ├─ web_support.py       # Web 常量与分页/格式化辅助
│  ├─ schema.sql           # 数据库结构
│  ├─ templates/           # Jinja2 页面
│  └─ static/              # CSS / JS / 本地 Chart.js
├─ deploy/nginx-adguard.conf.example
├─ deploy/Caddyfile.example
├─ tests/                  # 单元/集成测试与 Hypothesis 属性/状态机测试
├─ Dockerfile
├─ docker-compose.yml
├─ requirements.txt
├─ requirements-dev.txt    # 运行测试额外安装 Hypothesis
├─ .env.example
└─ README.md
```

## 许可与安全

本项目按现状提供，无任何明示或暗示担保。请自行评估数据合规、Telegram 平台规则与模型服务条款；不要把 API key、bot token 或 WebUI 密码写进代码、日志或 issue。发现安全问题时请私下联系维护者。
