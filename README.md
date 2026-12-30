# wechat-macos-reverse

**把本机 macOS 微信 4.2 变成可查询、可导出、可收发、可编程调度的本地数据与协议服务。**

- **读侧**：纯本地只读（APFS `cp -c` 快照 + SQLCipher 解密，不改原库）；解密库与汇总库都在你自己的机器上。
- **写/协议侧**：通过进程内注入的 `wxagent.dylib` 对接本地 HTTP/SSE/Webhook 服务 `wxr sendapi`（`:8779`），支持**免本地数据库密钥**直调文本发送、**`newsync` 实时收消息 + Webhook 推送**、好友/群管理、朋友圈、拍一拍、撤回、视频号/公众号等 20+ 私有 CGI 接口。

> 这是给自己账号做的数据与自动化工具，不是「微信客户端破解」教程。只处理**你自己的**设备与账号。

---

## 1 分钟了解 & 模式选择流程图

第一次使用不需要纠结全部概念——先决定你想用哪种模式：

- **模式 A（免密钥 · 最快上手）**：**不需要抓数据库主密钥**，只要装好 `wxagent.dylib` 副本就能发消息、实时收新消息（SSE / Webhook）、调协议接口、接 MCP。
- **模式 B（全量模式 · 含历史库）**：在模式 A 基础上多一步抓 32 字节主密钥，解锁历史聊天读取、全库搜索、离线导出 HTML、每日日报、语言画像与 `:8777` 三栏 Web 助手。

```mermaid
flowchart TD
    Start["开始：macOS Apple Silicon + 微信 4.2.x"] --> Q{"需要查历史聊天 / 搜索 / 导出 / Web 助手吗？"}
    Q -- "不需要（只要收发 / Webhook / MCP）" --> ModeA["模式 A：免密钥模式"]
    Q -- "需要（含全量历史记录）" --> ModeB["模式 B：全量模式"]

    ModeA --> A1["make setup-keyless"]
    A1 --> A2["需要：Xcode CLT + WeChat 4.2.x（无需 brew / 无需主密钥）"]
    A2 --> A3["能做：发消息 / newsync 实时收消息 / SSE 续传 / Webhook / 好友群朋友圈 API / MCP"]

    ModeB --> B1["brew install sqlcipher openssl@3 && make setup"]
    B1 --> B2["需要：上述依赖 + 登录时捕获 32 字节主密钥（@stdin 写入 0600 配置）"]
    B2 --> B3["能做：模式 A 全部能力 + 历史查询 / 搜索 / 日报 / export 汇总库 / HTML / :8777 Web 助手"]

    A3 --> Check["./wxr doctor 或 make doctor 体检"]
    B3 --> Check
```

---

## 新手极简上手（一步步照做）

### 第 1 步：确认环境前提（复制粘贴即可）

```bash
# 1. 确认芯片架构（必须输出 arm64；不支持 Intel x86_64）
uname -m

# 2. 确认微信版本（需为 4.2.x，开发实测基线 4.2.2）
defaults read /Applications/WeChat.app/Contents/Info.plist CFBundleShortVersionString
defaults read /Applications/WeChat.app/Contents/Info.plist CFBundleVersion

# 3. 确认是否已安装 Xcode Command Line Tools
xcode-select -p

# 4. 如果要使用「模式 B（全量模式）」，提前装编译依赖
brew install sqlcipher openssl@3

# 5. （可选）查看 SIP 状态（部分注入/调试排障时需要关注）
csrutil status
```

| 项目 | 要求 / 说明 |
|---|---|
| **系统与架构** | **macOS Apple Silicon（`arm64` / `arm64e`）**；不支持 Intel (`x86_64`)、Windows 或 Linux |
| **微信版本** | **WeChat for macOS `4.2.x`**（实测基线 `4.2.2` / build `270857`、`270861`；不兼容 `4.0.x` 及更早版本） |
| **微信安装包** | 官方 `.app` 约 `1.4 GB` 且属闭源商业软件，**本仓库不分发微信安装包/二进制**。建议自行备份一份 `4.2.x` 官方安装包并关闭自动更新 |
| **依赖说明** | 模式 A 只需 Xcode CLT；模式 B 编译 `wxq`/`wxdec`/`wxsql` 需要 `brew install sqlcipher openssl@3`（静态链接）。运行时仅依赖 Python 3 标准库与 macOS 自带 `libzstd` |

> [!TIP]
> 终端提前授予「系统设置 → 隐私与安全性 → 完全磁盘访问权限」（针对模式 B 读取微信容器目录 `~/Library/Containers/com.tencent.xinWeChat/...`），可以省去后续一大半权限报错。

### 第 2 步：克隆仓库并一键启动

```bash
git clone https://github.com/yuguangruan/wechat-macos-reverse.git
cd wechat-macos-reverse
```

二选一执行（支持 `make` 或直接用 `./wxr setup`）：

- **只想要收发 / 实时消息 / Webhook / MCP（模式 A，免密钥）：**
  ```bash
  make setup-keyless          # 等价于 ./wxr setup --mode keyless
  ```
- **还要历史聊天查询 / 搜索 / 导出 / Web 助手（模式 B，全量）：**
  ```bash
  make setup                  # 等价于 ./wxr setup --mode full
  # 可选：抓钥并写入配置后自动删除 wxkeys.log：
  # ./wxr setup --mode full --clean-log
  ```

`tools/setup-all.sh` 会在编译前先检查 Xcode CLT 与 Homebrew `sqlcipher`/`openssl@3`（缺失时给出精确安装命令）。终端里会发生什么（照着提示操作即可）：

1. **`[1/6]` 检查并构建工具**：缺哪个就自动编哪个（模式 A 执行 `make agent`；模式 B 执行 `make tools`）。
2. **`[2/6]` 静态自校验**：自动跑 `make probe`，确认本机 `wechat.dylib` 的核心符号与发送引擎兼容。
3. **`[3/6]` 检查副本**：若 `~/Applications/WeChat-wxr.app` 不存在，会自动用 `ditto` 复制并 ad-hoc 重签一份副本（**不会改动 `/Applications/WeChat.app` 原版**）。
4. **`[4/6]` 关闭个人微信**：仅关闭个人微信和 `WeChat-wxr.app`，**不会触碰企业微信（WeCom / WXWork）**。
5. **`[5/6]` 弹出微信窗口**：此时你只需要**在弹出的微信窗口里点击【登录】或【扫码登录】**（因为副本换了签名，首次需要重新登录一次）。
6. **`[6/6]` 自动校验与初始化**：
   - 模式 A：自动轮询 `./wxr agent ping` 和 `./wxr agent resolve`，就绪后即可使用 `./wxr send`、`./wxr sendapi`、`./wxr mcp`。
   - 模式 B：自动等待捕获 `rounds=256000` 主密钥（最长 180 秒，**全程不打印原始密钥**），经 `@stdin` 用 `wxq` 匹配账号目录并写入 `0600` 权限的 `~/.config/wxr/config.json`，最后自动跑 `./wxr doctor` 和一条「文件传输助手」自检。

### 第 3 步：体检确认

随时可以运行体检清单，它会清晰告诉你每一项是否就绪、以及缺什么该跑哪条命令：

```bash
./wxr doctor                  # 等价于 ./wxr status / make doctor
./wxr setup --check-only      # 同上，只体检不启动微信
```

典型输出项目：

- `系统架构`、`微信原版`、`微信副本`、`原生工具`（`wxq` / `wxdec` / `wxagent.dylib` / `wxhook.dylib`）
- `Agent 服务`（直连实时 `wxagent.sock` 探测 `ping`，不再检查旧版 `WxAgent.app`）
- `配置文件`、`账号`、`主密钥`（脱敏显示）、`微信数据库`（无 TCC 权限时优雅提示，不会崩溃）
- `汇总库`、`状态目录`、`LLM 模型`
- 末尾一行汇总：`能力概览：模式 A（免密钥收发/Webhook/MCP）= 就绪 ｜ 模式 B（历史库/搜索/导出/Web）= 就绪`

> [!NOTE]
> 可选全局安装：`python3 -m pip install -e .`；不装也完全没关系，`./wxr` 就是零依赖启动器。

---

## 手动分步流程（进阶 / 排查用）

如果你想清楚了解 `make setup` / `make setup-keyless` 在背后做了什么，或者某一步卡住了想单独重跑，按下面拆解操作：

```bash
# 1. 编译工具（含 universal arm64+arm64e 的 wxhook.dylib 与 arm64 的 wxagent.dylib）
make tools            # 模式 A 只需 make agent
make probe            # 静态校验 4.2.x Qt 链、Route K 与 Raw-PB CGI 引擎

# 2. 制作重签副本（不改动官方 /Applications/WeChat.app）
make agent-install    # 生成 ~/Applications/WeChat-wxr.app（使用 tools/wxagent.entitlements）

# 3A. 仅模式 A（免密钥）：退出官方微信后启动副本（仅注入 wxagent.dylib）
make agent-run
./wxr agent ping
./wxr agent resolve

# 3B. 模式 B（抓主密钥）：退出个人微信后同时注入 wxhook.dylib + wxagent.dylib
DYLD_INSERT_LIBRARIES="$PWD/build/wxhook.dylib:$PWD/build/wxagent.dylib" \
  "$HOME/Applications/WeChat-wxr.app/Contents/MacOS/WeChat" --wxr-agent >/tmp/wechat-wxr.log 2>&1 &

# 4. 登录完成后，从 ${TMPDIR}wxkeys.log 提取 rounds=256000 的 64 位 hex（不要外传）
grep -A 2 'rounds=256000' "${TMPDIR:-/tmp/}wxkeys.log" | head

# 5. 安全验证并写入配置（推荐用 @stdin 传密钥，避免出现在 ps 进程参数与历史记录里）
# 方式一：自动从 ${TMPDIR}wxkeys.log 提取密钥、自动匹配账号并写入 0600 配置（绝不回显明文密钥）
./wxr init --from-wxkeys --clean-log
# 方式二：手动传入密钥（省略 --account 时会自动通过 wx.detect_account(key) 匹配账号）
DB="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<账号目录>/db_storage/session/session.db"
printf '%s\n' "$KEY" | ./build/wxq "$DB" @stdin "select count(*) from sqlite_master"
printf '%s\n' "$KEY" | ./wxr init --key @stdin
unset KEY

# 6. 体检
./wxr doctor
```

> 密钥也可以只放环境变量 `WXR_DB_KEY` 不落盘；`wxq` / `wxdec` / `wxsql` 均支持 `@stdin` 和 `@env`（读 `WXR_DB_KEY`，`-` 为 `@env` 别名）。详情与失败情形见 [`docs/USAGE.md`](docs/USAGE.md)。

---

## 日常高频命令速查

### 模式 A（免密钥即可用）

```bash
./wxr doctor                                    # 环境体检（同 ./wxr status / make doctor）
./wxr setup --mode keyless                      # 一键免密钥引导（另有 --mode full / --check-only / --clean-log）
./wxr agent ping                                # 检查 wxagent.dylib 在线状态与微信版本
./wxr agent resolve                             # 校验 core_ok / cgi_ok / newsync_hook_ok
./wxr send --chat 文件传输助手 --text "hello"    # 发送测试消息
./wxr send --chat 项目群 --text "十点见" --dry   # 仅演练不发送
./wxr send --chat 项目群 --text "请查收" --at wxid_example_0001 --split-long --idempotency-key req-001
./wxr send --chat 项目群 --text "收到" --reply-to 1234567890123456789 --quote-prefix

./wxr sendapi                                   # 启动收发与协议服务 http://127.0.0.1:8779
./wxr sendapi --send-interval-ms 300 --webhook "http://127.0.0.1:9000/wechat-hook" --webhook-secret "my-secret"
./wxr mcp                                       # 启动 WeChat MCP Server（stdio）
make serve-mcp                                  # 启动 WeChat MCP HTTP 服务 :8780
```

### 模式 B（需先完成 `./wxr init`）

```bash
./wxr chats                                     # 会话列表（按最后消息时间）
./wxr messages --chat 文件传输助手 --limit 30    # 查看最近 30 条消息
./wxr ask --who 羽毛球 --yesterday --ask "最后定了几点"
./wxr search -q 分镜 --limit 20                 # 全库关键词搜索
./wxr digest --date 2026-11-19                  # 当天我参与过的会话日报
./wxr watch                                     # 增量监听新消息
./wxr export                                    # 全量解密 + 生成汇总库 export/wechat.db
./wxr html                                      # 生成可离线浏览的 export/index.html
./wxr serve                                     # 托管离线导出页 :8765
./wxr media                                     # .dat 图片解密与 WXGF/Opus 语音转码
./wxr persona --viz                             # 语言画像 + 可视化页
./wxr skill                                     # 生成回复风格 skill.md
./wxr web                                       # 启动历史助手 Web 服务 http://127.0.0.1:8777
```

---

## 服务与端口一览（默认安全收紧）

`wxr sendapi`（`8779`）与 `wxr web`（`8777`）完全解耦，共享语义层 `core`，互不依赖。两个服务**默认仅绑定 `127.0.0.1` 且默认关闭 CORS**，需要跨域联调时再显式开启 `--cors` 并建议配合 `--token`。

| 端口 / 端点 | 启动命令 | 用途说明 | 安全与定制参数 |
|---|---|---|---|
| **`127.0.0.1:8779`** | `./wxr sendapi`（`make serve-send`） | **项目 A · 收发与协议服务**：`sendapi_ui/` 控制台、单发/批量发消息、SSE 实时流、Webhook、好友/群/朋友圈/RawCGI | `--port` / `WXR_SENDAPI_PORT`；`--token` / `WXR_TOKEN`（`X-WXR-Token` 或 `?token=`）；**默认关闭 CORS**，需 `--cors [origin]` 或 `WXR_CORS_ORIGIN` / `WXR_CORS=1` 开启；`--send-interval-ms` / `WXR_SEND_MIN_INTERVAL_MS`；`--ui` |
| **`127.0.0.1:8777`** | `./wxr web`（`make serve-web`） | **项目 B · 历史助手 Web 服务**：三栏界面 `web/ui.html`、历史浏览、搜索、AI 总结与回复建议（需 `wxr init`） | `--port` / `WXR_WEB_PORT`；`--token` / `WXR_WEB_TOKEN` / `WXR_TOKEN`（`X-WXR-Token` 或 `?token=`）；**默认关闭 CORS**，需 `--cors [origin]` 或 `WXR_WEB_CORS` / `WXR_CORS_ORIGIN` / `WXR_CORS=1` 开启；`--ui` |
| **`127.0.0.1:8778`** | DSH 插件加载后自动拉起 | **DeepSeek Harness 插件本地服务**：供左侧栏「微信记录」页面调用 | 环境变量 `WX_BROWSER_PORT` |
| **`127.0.0.1:8765`** | `./wxr serve` | **离线导出浏览与搜索服务**：托管 `wxr html` 生成的 `export/` 静态页 | `./wxr serve <端口>` |
| **`127.0.0.1:8780` / `stdio`** | `./wxr mcp`（`make serve-mcp`） | **WeChat MCP Server**：MCP JSON-RPC 桥接（透传 `:8779`，支持权限档位与会话白名单） | `--profile readonly\|assistant\|full`；`--allow-chats`；`--http --port 8780` |
| **自定义（如 `:9000`）** | 你自己的接收端服务 | **Webhook 接收端示例**：配合 `--webhook` 使用，仓库不内置监听 `9000` | `--webhook` / `--webhook-secret` / `--webhook-self-echo` |
| **Unix Domain Socket** | `make agent-run` / `setup-all.sh` | `wxagent.sock`（位于微信容器 `tmp/wxagent.sock` 或 `$TMPDIR/wxagent.sock`） | `WXR_AGENT_SOCK` |

本地工具密钥传递安全：

```bash
# 推荐：@stdin 或 @env（从 WXR_DB_KEY 读取，- 为 @env 别名），密钥不会出现在 ps 参数中
printf '%s\n' "$KEY" | ./build/wxq "$DB" @stdin "select count(*) from sqlite_master"
WXR_DB_KEY="$KEY" ./build/wxdec "$IN_DB" @env "$OUT_DB"
WXR_DB_KEY="$KEY" ./build/wxsql "$DB" @env "SELECT count(*) FROM sqlite_master"
```

---

## API 与实时事件优化（参考 WeChatPadPro）

对照 WeChatPadPro 的 API 工程设计，`wxr sendapi`（`:8779`）与核心层已完成多轮**向后兼容的即刻增强**（零第三方依赖，不破坏任何既有接口）：

### 收发、实时事件与 Webhook 增强（`:8779`）

1. **请求追踪与结构化错误**：所有响应回显 `X-Request-ID`（缺失/非法自动生成 `req-<12hex>`），JSON 响应附加 `request_id`；`ok:false` 错误附带稳定字符串 `error_code`（如 `BAD_REQUEST` / `UNAUTHORIZED` / `NOT_FOUND` / `CONFLICT` / `IDEMPOTENCY_CONFLICT` / `QUOTE_NOT_ENABLED` / `RESOLVE_FAILED` / `RATE_LIMITED` / `AGENT_UNAVAILABLE` 等）；`429`/`503` 附带 `Retry-After` 与 `retry_after_seconds`。
2. **SSE 断点续传（512 条环形缓冲）**：`mode=sync` 消息帧输出标准 `id: <seq>` 行，连接 `/api/events?mode=sync&after_seq=N` 或带 `Last-Event-ID: N` 自动补发断线期间的消息，`hello` 帧返回 `after_seq` / `resumed` / `gap` / `earliest_seq` / `replayed`。
3. **Webhook 事件过滤、投递观测、SSRF 防护与 v2 签名**：`POST /api/webhook` 支持可选 `events` 白名单（别名 `message_types` / `messageTypes`，如 `["group"]`、`["sync_message"]`、`["msg_type:49"]`）；`GET /api/webhook` 新增最近 50 条脱敏 `recent_deliveries`（隐藏 URL query/userinfo）；保留原有 `X-WXR-Signature`（v1），并追加 `X-WXR-Delivery`、`X-WXR-Timestamp`、`X-WXR-Timestamp-Ms`、`X-WXR-Signature-Version: v2` 与 `X-WXR-Signature-V2`。重定向自动拦截非 `http(s)` / 本机或内网链路本地目标。
4. **事件预解析上下文**：保留全部既有字段，新增 `chat_kind`（`group` / `private` / `official` / `system`）、`reply_context`（其中 `new_msg_id` 以**字符串**返回，规避 JS 53 位整数精度丢失），以及轻量正则提取的 `event_meta`（`msg_type=49`/`37`/`42`）。
5. **消息发送全链路优化**：
   - **幂等去重（`client_request_id`）**：600s / 1024 条 TTL 内存表，同键同参返回 `deduplicated: true`，同键异参返回 `409 IDEMPOTENCY_CONFLICT`。
   - **可选发送限流（`429 RATE_LIMITED`）**：默认关闭（`0`），可通过 `--send-interval-ms` 或 `WXR_SEND_MIN_INTERVAL_MS` 开启最小发送间隔，超频返回 `429` + `Retry-After` + `retry_after_seconds` / `retry_after_ms`（`dry=true` 与幂等命中不计入）。
   - **批量发送（`POST /api/send/batch`）**：整批预校验通过后才发送第 1 条；默认上限 20（硬上限 50），支持 `delay_ms`（`0..5000`）、`stop_on_error`、`split_long`、`dry` 与逐条结果。
   - **长文本安全自动分片（`split_long` / `max_chars`）**：默认 2000 字符（范围 `100..8000`、24,000 UTF-8 字节硬上限），按段落→换行→句读→空白安全切分，`@` 仅附着首片，遇错即停不自动重试。
   - **群 `@` 提及（`at_list` / `mentions`）与引用回复（`reply_to` / `reply_context`）**：群 `@` 支持 `notify@all`，自动构造 `<msgsource><atuserlist>...</atuserlist></msgsource>` 并从 `core` 自动切换 `cgi`；引用回复默认安全返回 `422 QUOTE_NOT_ENABLED`，需显式传 `quote_fallback: true` / `quote_mode: "prefix"`（`quote_applied: "text_prefix"`）或 `quote_mode: "rawcgi"` / `WXR_ENABLE_QUOTE_CGI=1`。
   - **统一响应增强与 MCP 同步**：发送响应补齐 `wxid`、`chat_kind`、`new_msg_id_str`、`client_request_id`、`at_list`、`quote_applied`、`request_id`；`src/wxr/mcp.py` 同步升级 `wx_send_text` 并新增 `wx_send_batch`（逐条校验 `--allow-chats`）。

### P1 核心读侧与安全加固

- **多库分片 `message_*.db`**：按数字序号自动扫描全部消息分片（忽略 `message_fts.db` 等辅助库），支持跨分片合并消息与按分片独立映射 `_id2user`。
- **zstd 感知全文搜索**：转义 SQLite `LIKE` 通配符（`%`、`_`、`\` + `ESCAPE '\'`）；优先查较新的 `export/wechat.db`（过期或异常自动回退实时库），并在时间窗内自动解压 `WCDB_CT_message_content` zstd 压缩行。
- **线程安全快照与自动清理**：`snapshot()` 加 `RLock` 并原子替换；进程退出通过 `atexit` 自动清理 `/tmp/wxsnap_<pid>` 与 `/tmp/wxassist_<pid>` 临时目录。
- **60 秒缓存 TTL**：`_cache["tables"]` 与分片 `_cache["id2user"]` 均启用 60s TTL，长驻 `sendapi` / `web` 自动感知新会话与新联系人。
- **统一配置与安全加固**：统一收口至 `~/.config/wxr/config.json`（原子 `0600` 写入）；`./wxr init` 先验证再落盘；`/api/media/*` 限制允许目录（越界返回 `403`）；DSH 插件同样移除默认通配 CORS 并改用 `@stdin` 传密钥。

完整对比、P1/P2 协议演进路线图与字段规格见 [`docs/WECHATPADPRO_OPTIMIZATION.md`](docs/WECHATPADPRO_OPTIMIZATION.md)；全量 HTTP/SSE/Unix Socket 手册见 [`docs/API.md`](docs/API.md)。

---

## 新手常见坑与排障指南

| 问题 / 现象 | 原因 | 解决方法 |
|---|---|---|
| **`AMFIUnserializeXML` / 重签失败** | Entitlements plist XML 格式不合法（例如注释里出现双短横线 `--` 或漏了必需键） | 副本重签默认使用 `tools/wxagent.entitlements`；若自定义 plist，可参考 [`docs/entitlements.wx.plist.example`](docs/entitlements.wx.plist.example) 并先跑 `plutil -lint <plist>` 校验 |
| **`have 'arm64', need 'arm64e'`（或反之）** | dylib 架构与微信主程序或 `wechat.dylib` 不匹配 | 当前 `Makefile` 已将 `wxhook.dylib` 编为通用 `arm64 + arm64e`；`wxagent.dylib` 按 `wechat.dylib` 编为 `arm64`。若自己手编，请按 `make tools` 参数保持一致 |
| **找不到 `xwechat_files` 或 `PermissionError`** | macOS TCC 隐私保护阻止终端读取微信容器 | 打开「系统设置 → 隐私与安全性 → 完全磁盘访问权限」，勾选你的终端（Terminal / iTerm2 / Warp 等），完全重启终端后重试 |
| **`/tmp/wxkeys.log` 是空的 / 不存在** | macOS 上 `wxhook.dylib` 实际写入的是 `${TMPDIR}wxkeys.log`（通常是 `/var/folders/.../T/wxkeys.log`，权限 `0600`） | 用 `ls -la "${TMPDIR:-/tmp/}wxkeys.log"` 与 `grep -A 2 'rounds=256000' "${TMPDIR:-/tmp/}wxkeys.log"` 查看；确保是带 `wxhook.dylib` 启动并已完成登录 |
| **`filehelper` 与「文件传输助手」有什么区别？** | `filehelper` 是底层 `username`，`文件传输助手` 是展示备注名 | `./wxr send --chat` 与 `/api/send`、`/api/messages` 均支持自动解析；脚本集成时推荐传稳定的 `username`（如 `filehelper` 或 `@chatroom`） |
| **联系人昵称以 `0x` 开头显示乱码/变二进制** | 旧版将形如 `0x...` 的十六进制文本误判为 SQLite BLOB | 已在 `wx.py`（`_maybe_blob` / `_as_str`）与 `core.py` 修复，更新代码即可正常显示 |
| **SIP 状态疑惑（`csrutil status`）** | SIP 开启会阻止 `task_for_pid` / 调试器附加，但重签后的 `WeChat-wxr.app` + `DYLD_INSERT_LIBRARIES` 常规场景不一定需要关 SIP | 若使用 `memgrep` / `scan_keys` 附加或某些系统环境拒绝注入，再检查 `csrutil status`；日常优先走 `make setup` / `make setup-keyless` 副本方案 |
| **企业微信 / 多实例冲突** | 同时开着官方微信和 `WeChat-wxr.app` 会抢数据目录和 socket | `tools/setup-all.sh` 只会关闭个人微信，**绝不触碰企业微信（WeCom / WXWork）**；手动启动前先 ⌘Q 退出官方微信 |
| **`file is not a database (26)`** | key 错误、混用了其他账号的 key，或库被 `.factory` 化换钥 | 必须是 32 字节二进制 `sqlite3_key(db, key, 32)`（CLI 的 `PRAGMA key` 写法不可用）；用 `wxq <db> @stdin` 重新核对，遇到 `.factory` 请先停微信备份并参考 [`docs/RECOVERY.md`](docs/RECOVERY.md) |
| **卡片消息变 `[卡片消息]`** | 应用消息是 XML，macOS 自带 Python 缺 `expat` 时 `ElementTree` 会失败 | 导出流程已改用正则解析，通常不会再触发 |

---

## 能力总览

| 能力 | 状态 | 入口 |
|---|---|---|
| 抓账号主密钥（每账号一次） | ✅ | `make setup` / `wxhook.dylib` |
| 解密 `db_storage/*.db` 与单文件汇总库 | ✅ | `./wxr export` |
| 按「谁 + 时间 + 谁说的」查记录并总结 | ✅ | `./wxr ask` |
| 可离线浏览的聊天网页 / 朋友圈页 | ✅ | `./wxr html` / `./wxr serve` |
| 本地历史助手 HTTP 服务 + 三栏界面 | ✅ | `./wxr web`（`:8777`，默认关 CORS） |
| 收发与协议服务（控制台 + HTTP/SSE 续传/Webhook v2） | ✅ | `./wxr sendapi`（`:8779`），见 [`docs/API.md`](docs/API.md) |
| 某天「我参与过」的日报 / 增量监听 | ✅ | `./wxr digest` / `./wxr watch` |
| 语言画像 / 回复风格 skill | ✅ | `./wxr persona --viz` / `./wxr skill` |
| DSH 插件 / OpenClaw 工具 / MCP Server | ✅ | [`plugins/dsh`](plugins/dsh) / [`integrations/openclaw`](integrations/openclaw) / `./wxr mcp` |
| 无 UI 直发消息 / 好友与群管理 / 朋友圈 / 拍一拍 / 撤回 | ✅ | `./wxr send` / `./wxr sendapi`（免密钥） |
| 视频号 / 公众号 / Raw-PB 透传 | ✅ | `./wxr sendapi`：`/api/finder/call`、`/api/biz/appmsg`、`/api/rawcgi` |
| 解图片 / 语音 / 视频附件（`.dat` V1/V2、`WXGF`、`SILK_V3`/`Opus`） | ✅ | `./wxr media` / `:8779 /api/media/*` |
| 红包 / 转账（`mmpay-bin`） | ❌ | 仅静态记录路由边界，不实现支付绕过 |

更多细节：[`docs/FEATURES.md`](docs/FEATURES.md)、[`docs/USAGE.md`](docs/USAGE.md)、[`docs/API.md`](docs/API.md)、[`docs/WECHATPADPRO_OPTIMIZATION.md`](docs/WECHATPADPRO_OPTIMIZATION.md)、[`docs/ROADMAP.md`](docs/ROADMAP.md)、[`docs/PRIVATE_INTERFACES.md`](docs/PRIVATE_INTERFACES.md)。

---

## 工作原理与项目结构

```
db_storage/*.db (SQLCipher)
   │  cp -c 克隆（毫秒级，不动原文件）
   ▼
 /tmp 下的副本
   │  wxq <db> @stdin "select …"（READONLY + 只允许 SELECT）
   ▼
 TSV → zstd 解压 → XML 抽文本 → Name2Id 映射发送者
   │
   ├─ wxr ask / digest / watch     查询与日报
   ├─ export/wechat.db             汇总库（四张表）
   └─ web / DSH 插件 / 静态页面     界面
```

微信在运行时用 `sqlite3_key(db, key, 32)` 把 **32 字节账号级主密钥**交给 SQLCipher（同账号所有库共用一把 key，每个库各有 16 字节 salt；key 不落盘，从 `CCKeyDerivationPBKDF` 入参截获，详见 [`docs/REVERSE_ENGINEERING.md`](docs/REVERSE_ENGINEERING.md)）。

发送与协议侧通过 [`tools/wxagent.mm`](tools/wxagent.mm) → `build/wxagent.dylib` 实现双引擎接入：
1. **主路径（`via="core"`，Route K → CGI 兜底）**：主线程直调 `CoSendTextMessage`（不依赖打开聊天窗口），失败回落 `newsendmsg` CGI。
2. **UI 兜底（`via="slot"` / `via="key"`）**：保留 Qt 元数据槽与 AppKit 合成键路径。
3. **非协程 Raw-PB CGI 与免密钥实时收包**：自建 `CgiTaskBase` 桥接网络层 + 拦截 `newsync::Buf2Resp`，免数据库密钥提供协议接口、SSE 与 Webhook 推送。详见 [`docs/SEND_ANALYSIS.md`](docs/SEND_ANALYSIS.md)、[`docs/SEND_DESIGN.md`](docs/SEND_DESIGN.md)。

```
src/wxr/               Python 包（config / wx / core / llm / sendapi / mcp / web / pipeline）
tools/                 C/ObjC++ 工具：wxq / wxdec / wxsql / wxhook_dylib / wxagent / setup-all.sh
plugins/dsh/           DeepSeek Harness 插件：侧栏「微信记录」整页 + 本地 8778 服务
integrations/openclaw/ OpenClaw 工具：wx_chat、wx_digest
tests/                 单元测试（不需要微信、不需要密钥）
docs/                  API / USAGE / WECHATPADPRO_OPTIMIZATION / BUILD / ARCHITECTURE / REVERSE_ENGINEERING 等
```

分层约定见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)：**基础层（wx）→ 语义层（core）→ 能力层 → 入口层（CLI / 页面 / 插件）**。

---

## 安全与边界

- 仓库里**没有**任何真实密钥、wxid、聊天内容；示例统一使用 `wxid_example_0001` / `<KEY>`。
- 主密钥等价于你账号聊天数据的钥匙：别提交、别外发、别放进截图；CLI 传参统一推荐 `@stdin` / `@env`。
- 只用在自己账号、自己设备上；解密他人的库在多数司法辖区是违法的。
- 微信更新可能改变加密参数或库结构——升级后先跑 `./wxr doctor` 和一条 `./wxr chats` 验证。

---

## 参考

- [`ydotdog/wechat-export-macos`](https://github.com/ydotdog/wechat-export-macos)：4.0.x 的 `x'<key><salt>'` 扫描与 SQLCipher 参数，本项目的起点（4.2 上已失效）。
- SQLCipher 4 的页格式与 HMAC 计算。
- 微信 4.2 的 UI 栈是静态链接的 Qt（`mmui::*`），底层业务与网络走 C++20 协程服务与 `CgiClient::SendCgiCore`。

---

## 交流、合作与赞赏

如果这个项目对你有帮助，欢迎加群交流折腾经验、反馈问题，或请作者喝杯咖啡 ☕

- **QQ 交流群**：`947986727`（码农乌托邦）
- **商务 / 技术合作**：QQ `3114306330`（**添加好友请务必备注来意**）

<table>
  <tr>
    <td align="center" valign="middle" width="260">
      <img src="docs/assets/qq-group.jpg" height="280" alt="QQ 交流群：码农乌托邦（947986727）" />
    </td>
    <td align="center" valign="middle" width="260">
      <img src="docs/assets/qq-author.jpg" height="280" alt="作者 QQ：3114306330（添加请备注来意）" />
    </td>
    <td align="center" valign="middle" width="260">
      <img src="docs/assets/sponsor-wechat.png" width="240" alt="微信赞赏码（达不溜）" />
    </td>
  </tr>
  <tr>
    <td align="center"><sub><b>QQ 群：码农乌托邦（947986727）</b></sub></td>
    <td align="center"><sub><b>合作联系：QQ 3114306330（请备注来意）</b></sub></td>
    <td align="center"><sub><b>微信赞赏（达不溜）</b></sub></td>
  </tr>
</table>

---

## 免责声明与法律条款

1. **合法与个人研究用途**：本项目所有代码、逆向分析文档与工具仅用于个人数据备份与技术研究学习，**严禁**用于任何违反所在地法律法规、侵犯他人合法权益或用于黑灰产、垃圾营销、未授权信息采集等非正当用途。
2. **仅限本人账号与设备**：使用者须保证仅在**本人合法拥有**的设备及本人账号上使用本项目。任何未经授权对他人设备、账号或聊天数据库进行的解密、读取、导出与传播行为，均由行为人自行承担全部法律责任。
3. **风控与数据风险提示**：进程注入（`DYLD_INSERT_LIBRARIES`）、客户端重签名及调用非官方私有协议**存在触发账号风控（如强制下线、功能受限甚至封号）及数据异常的风险**；使用前请务必做好数据备份，并自行评估相关风险。
4. **责任豁免（AS-IS）**：本项目按「现状」提供，不作任何明示或暗示的担保。因下载、编译、运行、修改或二次分发本项目所引起的任何直接或间接损失、账号异常、数据损毁或法律纠纷，**均由使用者本人自行承担**，项目作者及贡献者不承担任何责任。
5. **权利声明与下架联系**：本仓库不包含任何微信客户端原始二进制文件或官方闭源受保护资源。若任何相关权利方认为本项目内容存在不妥之处，请通过上述联系方式联系作者并说明情况，核实后将第一时间配合修改或删除。

---

MIT License，见 [`LICENSE`](LICENSE)。
