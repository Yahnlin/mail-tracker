# Mail Tracker

[English](README.md) | [简体中文](README_zh.md)

一套**纯 IMAP、纯草稿箱、零硬删除、无数据库**的企业邮箱日常分拣、事项/供应商比价追踪与 Markdown 商务草稿 CLI 工具及 AI Agent Skill。

面向采购、工程与项目管理等日常邮件办公场景：让 AI 协助完成每日晨报、多供应商比价台账、超期催办提醒与无损排版草稿撰写，同时**绝不授予 Agent SMTP 发信权限、永久删除权限，也不依赖任何本地数据库**。

---

## 核心特性与安全设计

- **纯草稿模式（人工审核发信）**：不含任何 SMTP 发信功能。本地以 Markdown 撰写草稿后通过 `push-draft` 推送至服务器 IMAP 草稿箱，由你在 Outlook、网易邮箱大师或网页端复核并手动发送；手动发出的邮件会在下一次只读 `scan` 时自动从 `已发送` 发现并归档。
- **零硬删除原则**：`INBOX` 与 `Sent` 全程严格只读（`EXAMINE` / `BODY.PEEK`，绝不破坏未读红点）。无论是 `push-draft` 替换旧草稿还是 `delete-draft` 移除草稿，均会先校验 `X-Mail-Tracker-Nonce` 或 `Message-ID` 指纹，并**仅移入服务器回收站（`Trash`/`已删除`）**，永不执行永久物理销毁；误移的草稿可通过 `restore-draft` 原样无损恢复回草稿箱。
- **以服务器草稿箱为唯一真相**：`push-draft` 推送成功后默认自动清理 `drafts/` 下的本地临时 `.md` 与伴生引用文件（加 `--keep-local` 可保留）。需要修改服务器上的任何草稿（包括你刚在邮箱客户端里手动改过的草稿）时，直接 `pull-draft --uid <UID>` 拉取最新版编辑后 `push-draft` 即可无缝替换。
- **极速纯头扫描（零附件下载）**：`scan`、`list`、`search` 均采用批量 `HEADER.FIELDS + INTERNALDATE + BODYSTRUCTURE` 拉取，不下载大体积附件。`scan` 先在纯头阶段滤掉 OTP、忽略规则、已同步记录与周期性 FYI 日报折叠项，仅对幸存的新邮件拉取短正文片段（纯文本 4 KB / 纯 HTML 16 KB），并自动标注纯图片邮件的内联图数量。
- **纯文本台账 + 网盘同步友好**：通讯录、活跃事项台账与同步状态均以可读 UTF-8 YAML 存放在 `MAIL_TRACKER_DATA_DIR`（可直接放在 OneDrive 等同步盘），配合本机 OS 文件锁、写前解析校验+重试原子替换与 OneDrive 冲突副本检测。
- **防提示词注入与凭据零暴露**：外来邮件头、主题、附件名与正文在纯文本和 `--json` 模式下均包裹在随机 nonce 隔离边界内；邮箱凭据存放于工作区之外的 `~/.config/mail-tracker/mail.env`，所有日志与报错自动脱敏。

---

## 快速开始

### 环境要求

- Python `>= 3.11`
- [`uv`](https://docs.astral.sh/uv/)

### 1. 安装依赖

```bash
git clone https://github.com/Yahnlin/mail-tracker.git
cd mail-tracker
uv sync
```

### 2. 配置本机邮箱参数

将 [`mail.env.example`](mail.env.example) 复制为本机固定路径（**切勿**将真实配置放入代码仓库或 OneDrive 同步盘）：

- **Windows**：`%USERPROFILE%\.config\mail-tracker\mail.env`
- **macOS / Linux**：`~/.config/mail-tracker/mail.env`

仅需填写 3 个必填项（`IMAP_HOST`、`MAIL_USER`、`MAIL_PASSWORD`），其余 18 个可选参数留空即自动使用默认值：

```dotenv
IMAP_HOST=imap.corp.com
MAIL_USER=me@corp.com
MAIL_PASSWORD=your_client_auth_code
```

### 3. 运行环境体检

```bash
uv run --project /path/to/mail-tracker python /path/to/mail-tracker/scripts/mail_cli.py doctor --json
```

`doctor` 会检测 IMAP 连通性、目录自动探测（RFC 6154 特殊标记 + 中英文常见目录名兜底）、`MAIL_TRACKER_DATA_DIR` 原子读写健康度、OneDrive 冲突副本，并回显实际生效的配置与数据目录路径。

---

## 配置项与目录结构

### 环境变量一览（`mail.env`）

完整模板见 [`mail.env.example`](mail.env.example)，所有可选参数均支持留空走默认值：

| 参数名 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `IMAP_HOST` | 联机必填 | 无 | IMAP 服务器地址 |
| `IMAP_PORT` | 否 | `993` | IMAP 端口（`1–65535`） |
| `IMAP_SSL` | 否 | `true` | 是否启用 SSL/TLS（支持 `true`/`false`/`1`/`0`/`yes`/`no`/`on`/`off`） |
| `TLS_REJECT_UNAUTHORIZED` | 否 | `true` | 是否校验证书；仅内网自签证书报错时改为 `false` |
| `MAIL_USER` | 联机必填 | 无 | IMAP 登录账号 |
| `MAIL_PASSWORD` | 联机必填 | 无 | 客户端专用授权码（支持含 `$`；首尾含空格请用双引号包裹） |
| `MY_EMAIL` | 否 | 同 `MAIL_USER` | 本人主发件邮箱 |
| `MY_ALIASES` | 否 | 空 | 逗号分隔的个人别名邮箱，回复全部与分组展开时自动剔除 |
| `FOLDER_INBOX` | 否 | `INBOX` | 收件箱目录名 |
| `FOLDER_SENT` | 否 | 自动探测 | 已发送目录名 |
| `FOLDER_DRAFTS` | 否 | 自动探测 | 草稿箱目录名 |
| `FOLDER_TRASH` | 否 | 自动探测 | 回收站/已删除目录名（草稿替换与移除的唯一目标目录） |
| `MAIL_TRACKER_DATA_DIR` | 否 | `~/mail_tracker_data` | 核心业务数据目录（多机办公建议指向 OneDrive 同步目录） |
| `MAIL_TRACKER_TEMP_DIR` | 否 | 系统 Temp 下的 `mail_tracker_temp` | 本机临时目录（`drafts/`、`downloads/`、`locks/`），切勿同步 |
| `DEFAULT_SIGNATURE` | 否 | `signatures.yaml` 默认值或 `zh` | 默认签名 key、备注名、别名或 `none` |
| `MAX_ATTACHMENT_MB` | 否 | `15` | 推送草稿前预检的原始附件+内联图总大小上限（MB） |
| `OTP_SKIP_KEYWORDS` | 否 | `验证码,OTP,verification code,password reset,密码重置` | `scan` 自动跳过的验证码/重置密码关键词 |
| `IGNORED_SENDERS` | 否 | 空 | 逗号分隔的忽略发件人地址 |
| `IGNORED_DOMAINS` | 否 | 空 | 逗号分隔的忽略发件域名（自动匹配子域） |
| `IGNORED_SUBJECT_KEYWORDS` | 否 | 空 | 逗号分隔的非 OTP 系统噪音主题关键词（如 `异地登录,撤回通知`） |
| `FYI_SUBJECT_KEYWORDS` | 否 | 空 | 逗号分隔的周期性知会邮件主题关键词，在 `scan` 中折叠汇总计数（如 `项目日报,Daily Report`） |

> 可选进程级环境变量 `MAIL_ENV_FILE` 可用于临时指定读取其他路径的 `mail.env`。

### 目录结构

```text
MAIL_TRACKER_DATA_DIR/                  # 可跨机同步的核心业务数据
├── contacts.yaml                       # 人员池与多层级通讯录分组
├── sync_state.yaml                     # 已处理/已忽略邮件 Message-ID 账本
├── trackers/active/<id>.yaml           # 活跃事项、供应商报价卡片与时间线
├── templates/
│   ├── signatures.yaml                 # 可选多签名清单（亦兼容 signatures_index.yaml）
│   ├── signature_zh.md                 # Markdown/HTML 签名模板
│   └── signature_en.md
└── assets/                             # 签名引用的本地图片（如公司 Logo）

MAIL_TRACKER_TEMP_DIR/                  # 本机临时工作区（不同步）
├── drafts/                             # 临时 .md 草稿、.quote.html 与内联资源
├── downloads/                          # `read --save-attachments` / `forward` / `pull-draft` 下载的附件
└── locks/                              # 本机并发防冲突文件锁
```

### 自定义多签名（`templates/signatures.yaml`）

支持在 `templates/` 下通过 `signatures.yaml`（或 `signatures_index.yaml`）为任意套签名设置备注名与别名，并自动发现 `templates/*.md` 文件：

```yaml
default: en
signatures:
  en:
    label: 海外项目签名
    file: signature_en.md
    aliases: [海外, intl_en]
    notes: "英文签名，含 80x80 内联 Logo"
```

---

## 命令行速查

所有子命令均支持 `--json`，并可从任意外部工作目录调用：

```bash
uv run --project <项目目录> python <项目目录>/scripts/mail_cli.py <command> [options]
```

### 诊断与只读收信

| 命令 | 说明 |
|---|---|
| `doctor [--json]` | 检查 IMAP 连通性、目录探测、数据目录原子读写、OneDrive 冲突副本及生效路径 |
| `folders [--json]` | 列出服务器全部目录（含 Modified UTF-7 中文解码名与特殊用途标记） |
| `scan [--days 14] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--limit 40] [--include-processed] [--json]` | 双目录（`INBOX` + `Sent`）批量纯头+`BODYSTRUCTURE` 扫描，按邮件头 `Date` 精确过滤，支持噪音过滤、FYI 折叠、新邮件正文片段预览、截断提示与两层事项匹配 |
| `list [--folder INBOX] [--limit 20] [--unread] [--days 7] [--since ...] [--until ...] [--with-snippet\|--no-snippet] [--json]` | 只读列出邮件头元数据（列出草稿箱时默认自动附带正文 `snippet` 区分同主题多草稿） |
| `search [--folder INBOX] [--all-folders] [--from ...] [--to ...] [--subject ...] [--since ...] [--until ...] [--text ...] [--limit 50] [--with-snippet] [--json]` | 按条件检索单个或全部可选目录 |
| `read [--msg-id ID] [--uid UID [--folder INBOX]] [--save-attachments] [--json]` | 只读查看清洗后的邮件正文（带随机 nonce 隔离边界），可选将附件与内联图落盘 |

### 通讯录与多层级分组

| 命令 | 说明 |
|---|---|
| `contact find <query> [--json]` | 模糊检索联系人 |
| `contact upsert --id ID --name NAME --email EMAIL [--org ...] [--role ...] [--group ...] [--field to\|cc] [--notes ...] [--json]` | 新增或更新联系人（别名：`contact add`） |
| `group list [--json]` | 列出所有分组与成员数 |
| `group add-member --group GROUP --person-id ID [--field to\|cc] [--desc ...] [--json]` | 向分组添加成员 |
| `group remove-member --group GROUP --person-id ID [--field to\|cc] [--json]` | 从分组移除成员 |
| `group resolve <group1> [group2 ...] [--json]` | 展开分组并按 `To > Cc` 去重、自动剔除本人邮箱及别名 |

### 事项与多供应商追踪

| 命令 | 说明 |
|---|---|
| `track list [--json]` | 列出活跃事项及自动计算的 `waiting_days` / `waiting_vendors` 催办天数 |
| `track show <id_or_title> [--limit 50] [--vendor KEY] [--keyword KW] [--all] [--json]` | 查看供应商比价卡片与按条件筛选/切片的时间线 |
| `track search <query> [--json]` | 本地快速检索事项、供应商与时间线 |
| `track apply <plan.json \| -> [--dry-run] [--json]` | 单次原子提交新建事项、报价更新、时间线追加、跨事项挪动、忽略与同步状态（写入失败自动回滚） |

### 签名与草稿箱流

| 命令 | 说明 |
|---|---|
| `signature list [--json]` | 列出所有已注册与自动发现的签名模板、备注名与别名 |
| `new [--to ...] [--cc ...] [--bcc ...] [--group ...] [--subject ...] [--format html\|plain] [--signature KEY_OR_LABEL] [--json]` | 创建全新本地 `.md` 草稿 |
| `reply [--msg-id ID] [--uid UID [--folder INBOX]] [--all] [--to ...] [--cc ...] [--bcc ...] [--group ...] [--signature ...] [--json]` | 创建回复/回复全部草稿（串接会话头、折叠重复 `Re:` 前缀、生成原生样式引用头卡片并无损保留原 HTML；传 `--to` 覆盖主送，配合 `--all` 将其余原收件人自动移入 `Cc`） |
| `forward [--msg-id ID] [--uid UID [--folder INBOX]] [--to ...] [--cc ...] [--bcc ...] [--group ...] [--no-attachments] [--signature ...] [--json]` | 创建转发草稿（无损引用头卡片，默认附带原邮件常规附件） |
| `pull-draft [--uid UID] [--msg-id ID] [--json]` | 从服务器 IMAP 草稿箱只读拉取指定草稿（兼容客户端手动编辑重存后的草稿）为本地可编辑 `.md` |
| `push-draft <draft.md> [--keep-local] [--json]` | 编译 Markdown/隔离内联 CSS/签名/无损引用，追加新草稿并校验指纹将旧稿移入回收站，成功后默认自动清理本地临时文件 |
| `delete-draft [draft.md] [--uid UID] [--allow-external] [--delete-local] [--json]` | 将草稿箱中指定草稿移入服务器回收站（`Trash`/`已删除`），永不硬删除 |
| `restore-draft --uid UID [--copy] [--allow-non-draft] [--json]` | 将回收站中的草稿字节级无损移回草稿箱并补齐 `\Draft` 标记 |

---

## 作为 AI Agent Skill 使用

本仓库已按标准 Agent Skill 结构组织：

- [`SKILL.md`](SKILL.md)：完整的 Agent 操作手册（安全与防注入铁律、每日四段式晨报 SOP、草稿撰写与 `pull-draft` 续改 SOP、自包含 `track apply` JSON 示例）。
- [`references/reply_style.md`](references/reply_style.md)：中英文商务邮件语气、催办话术与 Markdown 表格规范。

---

## 开发与测试

运行全量离线自动化测试（共 288 项，覆盖配置校验、文件锁与原子写、IMAP 协议与 `BODYSTRUCTURE` 解析、MIME 编解码、防注入隔离、通讯录/事项追踪与 CLI 端到端流程）：

```bash
uv run pytest
```
