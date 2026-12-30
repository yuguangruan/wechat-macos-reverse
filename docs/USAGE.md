# 使用说明

假设你在自己的 Apple Silicon Mac 上安装了微信 `4.2.x`，想把它变成可查询、可导出、可收发、可编程调度的本地数据与协议工具。

> 读侧全程只读：所有查询跑在 APFS `cp -c` 克隆出来的副本上，不写微信目录、不碰运行中的文件句柄。
> 你的数据只在这台机器上，唯一会读到聊天内容的「外部」是你自己配的模型或你主动配置的 Webhook 接收端。

---

## 推荐路径：一键引导 + 体检

仓库已经把构建、静态校验、制作副本、启动注入、抓钥与初始化收进了 `tools/setup-all.sh`（macOS Bash 3.2 兼容，不会打印原始密钥，也不会触碰企业微信进程）：

```bash
# 模式 A（免密钥）：只要发消息 / 实时收消息 / Webhook / 协议 API / MCP
make setup-keyless          # 等价于 bash tools/setup-all.sh --mode keyless

# 模式 B（全量）：包含模式 A + 抓 32 字节主密钥 + 自动匹配账号 + @stdin 写入配置
# 需要先安装：brew install sqlcipher openssl@3
make setup                  # 等价于 bash tools/setup-all.sh --mode full
# 可用 ./wxr setup（支持 --mode keyless|full / --check-only / --clean-log）
./wxr setup --mode full --clean-log

# 查看引导脚本选项
bash tools/setup-all.sh --help

# 随时体检（alias: ./wxr status / make doctor / ./wxr setup --check-only）
./wxr doctor
```

脚本弹出 `WeChat-wxr.app` 窗口后，只需点击【登录】或【扫码登录】即可：
- `keyless` 模式会自动等待 `./wxr agent ping` 与 `./wxr agent resolve` 就绪；
- `full` 模式会额外等待 `rounds=256000` 主密钥写入 `${TMPDIR}wxkeys.log`，用 `wxq <db> @stdin` 验证匹配账号目录，经 `./wxr init --account <账号> --key @stdin` 写入 `0600` 配置，最后自动跑 `./wxr doctor` 与「文件传输助手」自检。

可选：`python3 -m pip install -e .` 装成全局 `wxr` 命令；不装也完全不影响，下面所有 `wxr ...` 都可以直接用 `./wxr ...`。

---

## 手动分步流程（排查 / 进阶用）

### 1. 编译工具与静态自校验

```bash
# 仅模式 A（只需 Xcode CLT）
make agent && make probe

# 模式 B（需先 brew install sqlcipher openssl@3）
make tools && make probe
```

`Makefile` 已将 `wxhook.dylib` 编为 `arm64 + arm64e` 通用库，`wxagent.dylib` 编为与 `wechat.dylib` 一致的 `arm64`。

### 2. 制作重签副本（不改官方 `/Applications/WeChat.app`）

```bash
make agent-install          # 默认复制到 ~/Applications/WeChat-wxr.app（使用 tools/wxagent.entitlements）
```

> 若手动编写 entitlements plist，可参考 [`entitlements.wx.plist.example`](entitlements.wx.plist.example)，重签前先用 `plutil -lint <plist>` 确认 XML 合法，避免 `AMFIUnserializeXML` 错误。

### 3A. 仅免密钥模式启动

```bash
# 先 ⌘Q 完全退出官方微信（不影响企业微信）
make agent-run
./wxr agent ping
./wxr agent resolve
```

### 3B. 手动抓取账号主密钥（模式 B，每账号一次）

微信用 SQLCipher 加密每个库，**每个账号一把 32 字节主密钥**，账号内所有库共用。密钥不落盘，只在运行时存在，需要从进程里截获：

```bash
# 1) 检查前提（如走调试/内存附加路线，SIP 需 disabled；副本 + DYLD 注入按环境实测）
csrutil status
codesign -dv /Applications/WeChat.app 2>&1 | grep -E "Authority|flags"

# 2) 同时注入 wxhook.dylib 与 wxagent.dylib 启动副本并登录
DYLD_INSERT_LIBRARIES="$PWD/build/wxhook.dylib:$PWD/build/wxagent.dylib" \
  "$HOME/Applications/WeChat-wxr.app/Contents/MacOS/WeChat" --wxr-agent >/tmp/wechat-wxr.log 2>&1 &

# 3) 登录后从 ${TMPDIR}wxkeys.log（注意不是固定 /tmp/wxkeys.log，权限 0600）提取 rounds=256000
grep -A 2 'rounds=256000' "${TMPDIR:-/tmp/}wxkeys.log" | head
```

拿到 `pw=<64 位十六进制>` 的那串，记成 `KEY`。**推荐通过 `@stdin` 或 `@env` 传入**，避免密钥出现在 `ps` 参数与 shell 历史里：

```bash
# 方式一（推荐）：自动读取 ${TMPDIR}wxkeys.log、自动匹配账号并先验证后写入 0600 配置
# 加 --clean-log 可在成功后自动删除 wxkeys.log
./wxr init --from-wxkeys --clean-log

# 方式二：通过 @stdin 手动传密钥（省略 --account 时自动调用 wx.detect_account 匹配账号）
DB="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<账号>/db_storage/session/session.db"

# 验证密钥（输出数字即成功）
printf '%s\n' "$KEY" | ./build/wxq "$DB" @stdin "select count(*) from sqlite_master"
# 也支持 @env（从 WXR_DB_KEY 读取，- 为 @env 别名）：
# WXR_DB_KEY="$KEY" ./build/wxq "$DB" @env "select count(*) from sqlite_master"

# 写入 ~/.config/wxr/config.json (0600)（先验证 64 位 hex 与可读性，失败不落盘）
printf '%s\n' "$KEY" | ./wxr init --key @stdin
unset KEY

# 体检
./wxr doctor
```

> `wxdec` 与 `wxsql` 同样支持 `<keyhex|@stdin|@env>`。
> 如果只打算临时跑一次命令、不想把密钥落盘，直接设置环境变量 `WXR_DB_KEY` 即可。

---

## 常见使用场景

### 场景 A：实时收发、Webhook 与 MCP（免密钥可用）

```bash
# 收发与协议服务（默认 127.0.0.1:8779，默认关闭 CORS）
./wxr sendapi
# 开启 token、指定来源 CORS 与可选防刷最小间隔（超频返回 429）：
./wxr sendapi --port 8779 --token "<TOKEN>" --cors "http://127.0.0.1:5173" --send-interval-ms 300
# 开启 Webhook（支持 v1 X-WXR-Signature 与 v2 X-WXR-Signature-V2）：
./wxr sendapi --webhook "http://127.0.0.1:9000/wechat-hook" --webhook-secret "<SECRET>"

curl -s http://127.0.0.1:8779/health
curl -s http://127.0.0.1:8779/api/resolve
curl -s -X POST http://127.0.0.1:8779/api/send -H 'Content-Type: application/json' \
  -d '{"chat":"文件传输助手","text":"hello"}'

# 实时 SSE 流（mode=sync 免密钥，支持 after_seq / Last-Event-ID 断点续传，512 条缓冲）
curl -sN 'http://127.0.0.1:8779/api/events?mode=sync'
curl -sN -H 'Last-Event-ID: 10' 'http://127.0.0.1:8779/api/events?mode=sync'

# 查看 Webhook 配置、过滤事件与最近 50 条脱敏投递日志
curl -s http://127.0.0.1:8779/api/webhook

# Agent 直检与发消息
./wxr agent ping
./wxr agent resolve
./wxr agent status
./wxr agent tree
./wxr send --chat 文件传输助手 --text "wxr selftest"
./wxr send --chat 项目群 --text "明天十点" --dry    # 只演练不发
./wxr send --chat 项目群 --text "请查收" --via cgi --at wxid_example_0001 --idempotency-key req-001
./wxr send --chat 项目群 --text "超长消息..." --split-long --max-chars 2000
./wxr send --chat 项目群 --text "收到" --reply-to 1234567890123456789 --quote-prefix
```

> 完整的 HTTP / SSE / Webhook 与发送优化规格（`X-Request-ID`、`error_code`、`retry_after_seconds`、SSE 续传、Webhook `events` 过滤与 v2 签名、`client_request_id` 幂等、`/api/send/batch`、`split_long`、群 `@` 提及、引用回复、`429` 限流、预解析 `chat_kind` / `reply_context` / `event_meta`）见 [`API.md`](API.md) 与 [`WECHATPADPRO_OPTIMIZATION.md`](WECHATPADPRO_OPTIMIZATION.md)。

### 场景 B：查历史「某人上周说了什么」（需先 `./wxr init`）

```bash
./wxr chats
./wxr messages --chat 老婆 --limit 30
./wxr search -q 羽毛球 --days 7 --limit 20
./wxr ask --who "老婆" --days 7
./wxr ask --who "羽毛球" --yesterday --ask "最后定的是几点"
./wxr ask --who "项目群" --by 老王 --from 2026-10-20 --to 2026-11-15

# 通过 HTTP 查询（同样默认关闭 CORS，可按需加 --token / --cors）
./wxr web --port 8777
curl -s 'http://127.0.0.1:8779/api/chats'
curl -s 'http://127.0.0.1:8779/api/contacts?q=球&kind=group'
curl -s 'http://127.0.0.1:8779/api/messages?chat=汉阳菜鸟群&limit=20'
curl -s 'http://127.0.0.1:8779/api/messages?chat=汉阳菜鸟群&limit=20&before=55540'
curl -s 'http://127.0.0.1:8779/api/search?q=羽毛球&days=7'
```

`--who` 支持备注、昵称、群名的模糊匹配，命中多个会列出来让你选。加 `--json` 可以喂给别的脚本。

### 场景 C：把全部记录导出来自己分析

```bash
./wxr export                                # 解出 out/<账号>/*.db 并汇总 export/wechat.db
./wxr html                                  # 生成可离线浏览的网页
open export/index.html
./wxr serve 8765                            # 可选：启动带搜索的静态浏览服务
```

`export/wechat.db` 里有四张表（`messages` / `chats` / `contacts` / `moments`），可以直接用 SQLite 工具查：

```sql
select date(ts,'unixepoch','localtime') d, count(*) n
from messages where direction='out' group by d order by d desc limit 10;

select chat, text, datetime(ts,'unixepoch','localtime')
from messages where text like '%合同%' order by ts desc limit 20;
```

### 场景 D：每天收一份「今天我聊了啥」

```bash
./wxr digest                                # 今天的日报
./wxr digest --date 2026-11-19              # 指定日期
./wxr digest --json                         # 结构化，给 agent 二次加工
./wxr digest --push                         # 顺带推到企业微信群机器人（需 webhook）
```

口径是「我参与过」——当天我在这个会话里发过言才算。输出分【群里】【私聊】【还没回】。

### 场景 E：在 DSH 里点开就看

```bash
node plugins/dsh/setup.mjs --account <账号> --key "$KEY"
dsh plugin install ./plugins/dsh          # 或用插件管理界面装 tgz
```

页面自带服务（`127.0.0.1:8778`），端口冲突用 `WX_BROWSER_PORT` 改。

### 场景 F：让 AI 学我说话

```bash
./wxr persona --viz                         # 统计 + 画像卡 + 可视化页
./wxr skill                                 # → ~/.cache/wxr/skill.md
```

---

## 常见报错与排查

| 报错 / 现象 | 原因 | 处理 |
|---|---|---|
| `AMFIUnserializeXML` | entitlements plist XML 非法或含非法注释（如 `--`） | 默认用 `tools/wxagent.entitlements`；自定义 plist 前先跑 `plutil -lint <plist>` |
| `have 'arm64', need 'arm64e'` | dylib 架构不匹配 | `make hook` 已编译通用 `arm64 + arm64e` 的 `wxhook.dylib`；`wxagent.dylib` 为 `arm64` |
| 找不到 `xwechat_files` / `PermissionError` | macOS TCC 未给终端授权 | 系统设置 → 隐私与安全性 → 完全磁盘访问权限，勾选你的终端后重启终端 |
| 日志里没有 `rounds=256000` | dylib 未注入主进程、未完成登录，或看错了路径 | 检查 `${TMPDIR:-/tmp/}wxkeys.log`（不是固定 `/tmp/wxkeys.log`）与 `/tmp/wechat-wxr.log` |
| `file is not a database (26)` / `prepare rc=26` | key 不对；对明文库传了 key；或库被 `.factory` 化换钥 | 核对账号与 key；明文库不要传 key；见 [`RECOVERY.md`](RECOVERY.md) |
| `backup is not supported with encrypted databases` | 用了 `sqlite3_backup_*` | 改用 `ATTACH ... KEY ''` + `sqlcipher_export`（`wxdec` 已实现） |
| 昵称以 `0x` 开头变成二进制 | 旧版误判十六进制字符串为 BLOB | 已在 `wx.py`（`_maybe_blob` / `_as_str`）与 `core.py` 修复 |
| `filehelper` 与中文名混用 | `filehelper` 是 `username`，`文件传输助手` 是展示名 | CLI / API 均支持自动解析；程序集成建议用稳定的 `username` |
| 与企业微信冲突 / 重复实例 | 同时开了官方个人微信与 `WeChat-wxr.app` | `setup-all.sh` 仅停止个人微信，不碰企业微信；手动启动前先 ⌘Q 退出官方微信 |
| 卡片消息全是 `[卡片消息]` | Python 缺 `expat`，XML 解析静默失败 | `wxr export` 已改用正则解析 |
| 搜不到 `Msg_xxx` 表 | 公众号会话（`gh_` 开头）没有消息分表 | 正常，跳过 |
| DSH 页面白屏 | 服务没起来 / 端口被占 | `curl 127.0.0.1:8778/api/health`，或换 `WX_BROWSER_PORT` |
| 历史记录突然没了 | 微信检测到异常把库 `.factory` 化并换钥 | 见 [`RECOVERY.md`](RECOVERY.md)，立即停微信并保留副本 |

---

## 数据在哪

```
~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<账号>/
├── db_storage/           约 20 个加密库（message/session/contact/sns/favorite/…）
├── msg/attach/<md5(会话)>/YYYY-MM/Img/*.dat    图片（可用 ./wxr media 解密）
├── msg/file/YYYY-MM/                           文件（明文）
└── msg/video/YYYY-MM/<md5>.mp4                 视频（明文）
```

表名映射：会话 `username` → `Msg_<md5(username)>`，例 `1747540946@chatroom` → `Msg_06253a6da34461adde81ff87b44dfab1`。
发送者：`Msg_*.real_sender_id` ↔ `Name2Id` 的 rowid ↔ `Name2Id.user_name`。

---

## 安全与边界

- 只处理**自己账号**、本机设备数据；不含云端多槽位登录，不含支付/红包绕过（`mmpay-bin`）。
- `:8779`（`sendapi`）与 `:8777`（`web`）均默认仅绑定 `127.0.0.1` 且**默认关闭 CORS**；如需跨端口调试或局域网访问，请显式配置 `--cors` 与 `--token`。
- 配置统一存于 `~/.config/wxr/config.json`（原子 `0600` 写入）；`/api/media/*` 仅允许读取受控目录，越界返回 `403`。
- 解密后的数据和主密钥是你的隐私：别提交进 git，别外发；CLI 传参统一推荐 `@stdin` / `@env`。
- 如不需要注入能力了，退出 `WeChat-wxr.app` 换回官方 `/Applications/WeChat.app` 即可。

## 相关文档

- [`API.md`](API.md)：`:8779` 完整 HTTP / SSE / Webhook / Unix Socket 手册
- [`WECHATPADPRO_OPTIMIZATION.md`](WECHATPADPRO_OPTIMIZATION.md)：WeChatPadPro API 对标与 `sendapi` 增强方案
- [`BUILD.md`](BUILD.md)：手动编译参数与架构说明
- [`RECOVERY.md`](RECOVERY.md)：`.factory` 换钥与恢复复盘
