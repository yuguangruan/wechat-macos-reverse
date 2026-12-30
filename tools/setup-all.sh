#!/usr/bin/env bash
# 一键环境引导与启动脚本（macOS Bash 3.2 兼容）。
#
# 模式：
#   --mode full     （默认）构建工具 → make probe → 安装/启动 WeChat-wxr.app
#                   （注入 wxhook.dylib + wxagent.dylib）→ 等待登录抓钥 →
#                   用 @stdin 校验并匹配账号目录 → ./wxr init → ./wxr doctor / send 自检
#   --mode keyless  免密钥模式：构建 wxagent.dylib → make probe → 安装/启动
#                   WeChat-wxr.app（仅注入 wxagent.dylib）→ 验证 agent ping & resolve
#   --help / -h     显示帮助
#
# 安全说明：不会打印原始 64 位密钥，也不会触碰企业微信（WeCom/WXWork）进程。
set -euo pipefail

MODE="full"
CLEAN_LOG=0
WAIT_AGENT_SEC=90
WAIT_KEY_SEC=180

usage() {
  cat <<'EOF'
用法：bash tools/setup-all.sh [--mode full|keyless] [--clean-log] [--help]

选项：
  --mode full     完整模式（默认）：
                    1) 检查依赖（CLT / sqlcipher / openssl@3）与构建原生工具
                    2) 运行 make probe 静态校验
                    3) 缺少 ~/Applications/WeChat-wxr.app 时调用 tools/agent-install.sh
                    4) 注入 wxhook.dylib + wxagent.dylib 启动 WeChat-wxr.app
                    5) 等待登录捕获主密钥，经 @stdin 调用 wxq 匹配账号目录
                    6) 调用 ./wxr init（密钥经 @stdin 传入）写入 0600 配置
                    7) 运行 ./wxr doctor 与 ./wxr send 文件传输助手自检
  --mode keyless  免密钥模式（只需实时收发 / Webhook / MCP，不读历史 DB）：
                    1) 检查 CLT 与构建 wxagent.dylib（缺少时自动 make agent）
                    2) 运行 make probe 静态校验
                    3) 缺少 ~/Applications/WeChat-wxr.app 时调用 tools/agent-install.sh
                    4) 仅注入 wxagent.dylib 启动 WeChat-wxr.app
                    5) 验证 ./wxr agent ping 与 ./wxr agent resolve
  --clean-log     full 模式下密钥验证并写入配置后，自动删除 ${TMPDIR}wxkeys.log
  -h, --help      显示本帮助并退出

环境变量：
  WXR_APP         覆盖副本路径（默认：$HOME/Applications/WeChat-wxr.app）
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --mode)
      if [ "$#" -lt 2 ]; then
        echo "错误：--mode 需要参数（full 或 keyless）" >&2
        exit 2
      fi
      MODE="$2"
      shift 2
      ;;
    --mode=*)
      MODE="${1#--mode=}"
      shift
      ;;
    --clean-log)
      CLEAN_LOG=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：${1}（查看用法：bash tools/setup-all.sh --help）" >&2
      exit 2
      ;;
  esac
done

case "$MODE" in
  full|keyless) ;;
  *)
    echo "错误：不支持的模式「${MODE}」（可选：full 或 keyless）" >&2
    exit 2
    ;;
esac

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="${WXR_APP:-$HOME/Applications/WeChat-wxr.app}"
HOOK="$ROOT/build/wxhook.dylib"
AGENT="$ROOT/build/wxagent.dylib"
WXQ="$ROOT/build/wxq"
WXDEC="$ROOT/build/wxdec"
WXSQL="$ROOT/build/wxsql"
WXR="$ROOT/wxr"

TMPBASE="${TMPDIR:-/tmp/}"
TMPBASE="${TMPBASE%/}/"
LOG="${TMPBASE}wxkeys.log"
RUNLOG="/tmp/wechat-wxr.log"
FILES_ROOT="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"

stop_matching() {
  local pattern="$1"
  local pids
  pids=$(pgrep -f "$pattern" || true)
  if [ -n "$pids" ]; then
    for p in $pids; do
      kill -TERM "$p" 2>/dev/null || true
    done
    for _ in $(seq 1 20); do
      pgrep -f "$pattern" >/dev/null || break
      sleep 0.5
    done
  fi
}

wait_agent_ping() {
  local max_sec="$1"
  local wxpid="$2"
  local i
  for i in $(seq 1 "$max_sec"); do
    if [ -n "$wxpid" ] && ! kill -0 "$wxpid" 2>/dev/null; then
      echo "微信进程提前退出，最后 10 行日志："
      tail -n 10 "$RUNLOG" || true
      return 1
    fi
    if "$WXR" agent ping --timeout 2 >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  return 1
}

if [ ! -e "$WXR" ]; then
  echo "缺少必需文件：${WXR}" >&2
  exit 1
fi

check_clt() {
  if ! xcode-select -p >/dev/null 2>&1 || ! command -v cc >/dev/null 2>&1; then
    echo "缺少 macOS Command Line Tools，请先运行：" >&2
    echo "  xcode-select --install" >&2
    exit 1
  fi
}

check_brew_deps() {
  local missing=""
  local sqlc_dir="/opt/homebrew/opt/sqlcipher"
  local ossl_dir="/opt/homebrew/opt/openssl@3"
  if command -v brew >/dev/null 2>&1; then
    sqlc_dir="$(brew --prefix sqlcipher 2>/dev/null || echo "$sqlc_dir")"
    ossl_dir="$(brew --prefix openssl@3 2>/dev/null || echo "$ossl_dir")"
  fi
  if [ ! -f "${sqlc_dir}/lib/libsqlcipher.a" ]; then
    missing="${missing} sqlcipher"
  fi
  if [ ! -f "${ossl_dir}/lib/libcrypto.a" ]; then
    missing="${missing} openssl@3"
  fi
  if [ -n "$missing" ]; then
    echo "缺少构建依赖：${missing# }" >&2
    echo "请先运行：" >&2
    echo "  brew install${missing}" >&2
    exit 1
  fi
}

echo "== 模式：${MODE}"

echo "== 1/6 检查并构建工具"
if [ "$MODE" = "keyless" ]; then
  if [ ! -e "$AGENT" ]; then
    check_clt
    echo "   缺少 ${AGENT}，执行 make agent ..."
    (cd "$ROOT" && make agent)
  else
    echo "   已就绪：${AGENT}"
  fi
else
  NEED_TOOLS=0
  for f in "$WXQ" "$WXDEC" "$WXSQL" "$HOOK" "$AGENT"; do
    if [ ! -e "$f" ]; then
      NEED_TOOLS=1
      break
    fi
  done
  if [ "$NEED_TOOLS" -eq 1 ]; then
    check_clt
    check_brew_deps
    echo "   存在缺失的原生工具，执行 make tools ..."
    if ! (cd "$ROOT" && make tools); then
      echo "提示：若缺少依赖，请先执行 brew install sqlcipher openssl@3" >&2
      exit 1
    fi
  else
    echo "   原生工具均已就绪"
  fi
fi

echo "== 2/6 静态自校验（make probe）"
(cd "$ROOT" && make probe)

echo "== 3/6 检查微信副本（${APP}）"
if [ ! -d "$APP" ]; then
  echo "   未找到副本，执行 tools/agent-install.sh ..."
  bash "$ROOT/tools/agent-install.sh" /Applications/WeChat.app "$APP"
else
  echo "   已存在：${APP}"
fi

if [ ! -e "$APP/Contents/MacOS/WeChat" ]; then
  echo "缺少可执行文件：${APP}/Contents/MacOS/WeChat" >&2
  exit 1
fi

echo "== 4/6 关闭正在运行的个人微信（不影响企业微信）"
stop_matching "^/Applications/WeChat\.app/Contents/MacOS/WeChat"
stop_matching "^${APP}/Contents/MacOS/WeChat"
stop_matching "^${APP}/Contents/MacOS/WeChatAppEx\.app/"

if [ "$MODE" = "keyless" ]; then
  echo "== 5/6 启动 WeChat-wxr.app（仅注入 wxagent.dylib，免密钥模式）"
  DYLD_INSERT_LIBRARIES="${AGENT}" \
    "$APP/Contents/MacOS/WeChat" --wxr-agent >"$RUNLOG" 2>&1 &
  WXPID=$!
  echo "   已启动 pid=${WXPID}（日志：${RUNLOG}）"
  echo "   >>> 如弹出登录窗口，请点击【登录】或【扫码登录】<<<"

  echo "== 6/6 验证 ./wxr agent ping 与 ./wxr agent resolve"
  if ! wait_agent_ping "$WAIT_AGENT_SEC" "$WXPID"; then
    echo "超时未连上 wxagent.dylib socket（日志：${RUNLOG}）。"
    echo "可手动检查：./wxr doctor 或 tail -n 20 ${RUNLOG}"
    exit 1
  fi
  echo "-- ./wxr agent ping --"
  "$WXR" agent ping || true
  echo
  echo "-- ./wxr agent resolve --"
  "$WXR" agent resolve || true

  cat <<'TIP'

完成（免密钥模式）！现在 WeChat-wxr.app 已注入 wxagent.dylib，可以直接使用：
  ./wxr doctor                                    # 查看环境体检清单
  ./wxr send --chat 文件传输助手 --text "hi"       # 发送测试消息
  ./wxr sendapi                                   # 启动收发与协议服务 http://127.0.0.1:8779
  ./wxr mcp                                       # 启动 WeChat MCP Server（stdio）

如需历史记录读取 / 全库搜索 / 导出 HTML / Web 助手，再运行：
  make setup                                      # 完整模式（抓钥 + 初始化配置）
TIP
  exit 0
fi

# ── full 模式 ──
rm -f "$LOG"

echo "== 5/6 启动 WeChat-wxr.app（注入 wxhook.dylib + wxagent.dylib）"
DYLD_INSERT_LIBRARIES="${HOOK}:${AGENT}" \
  "$APP/Contents/MacOS/WeChat" --wxr-agent >"$RUNLOG" 2>&1 &
WXPID=$!
echo "   已启动 pid=${WXPID}（日志：${RUNLOG}）"
echo "   >>> 请在弹出的微信窗口里点击【登录】或【扫码登录】<<<"

echo "== 6/6 等待抓取主密钥（最长 ${WAIT_KEY_SEC} 秒）..."
MATCH_OUT=""
ACC=""
KEY=""
for _ in $(seq 1 "$WAIT_KEY_SEC"); do
  if ! kill -0 "$WXPID" 2>/dev/null; then
    echo "微信进程提前退出，最后 10 行日志："
    tail -n 10 "$RUNLOG" || true
    exit 1
  fi

  if [ -f "$LOG" ]; then
    # 提取 PBKDF2 pwlen=32 rounds=256000 对应的 64 位 hex，并用 wxq @stdin 验证账号目录
    CANDS=$(python3 - "$LOG" <<'PY'
import re, sys
try:
    text = open(sys.argv[1], "r", errors="ignore").read()
except OSError:
    sys.exit(0)
pat = re.compile(
    r"PBKDF2[^\n]*\bpwlen=32\b[^\n]*\brounds=256000\b[^\n]*\n\s*pw=([0-9a-fA-F]{64})\b"
)
seen = []
for m in pat.finditer(text):
    k = m.group(1).lower()
    if k not in seen:
        seen.append(k)
for k in seen:
    print(k)
PY
)
    if [ -n "$CANDS" ]; then
      if [ ! -d "$FILES_ROOT" ]; then
        echo "找不到账号目录：${FILES_ROOT}"
        echo "请确认当前终端有访问微信容器的权限（系统设置 → 隐私与安全性 → 完全磁盘访问权限）。"
        exit 1
      fi
      while IFS= read -r k; do
        [ -n "$k" ] || continue
        for accdir in "$FILES_ROOT"/*; do
          [ -d "$accdir" ] || continue
          db="$accdir/db_storage/session/session.db"
          [ -f "$db" ] || continue
          if printf '%s\n' "$k" | "$WXQ" "$db" @stdin "select count(*) from sqlite_master" >/dev/null 2>&1; then
            ACC="$(basename "$accdir")"
            KEY="$k"
            MATCH_OUT="ok"
            break 3
          fi
        done
      done <<< "$CANDS"
    fi
  fi
  sleep 1
done

if [ -z "$MATCH_OUT" ]; then
  echo "超时未捕获到可验证的主密钥。"
  if [ -f "$LOG" ]; then
    echo "诊断：wxhook 日志行数=$(wc -l < "$LOG" | tr -d ' ')，rounds=256000 条数=$(grep -c 'rounds=256000' "$LOG" || true)"
  else
    echo "诊断：未生成 ${LOG}（请确认是否在本机终端直接运行且已点击登录）"
  fi
  exit 1
fi

echo "   已捕获并匹配账号：${ACC}（密钥已隐藏，经 @stdin 写入 0600 配置）"
printf '%s\n' "$KEY" | "$WXR" init --account "$ACC" --key @stdin
unset KEY

if [ "$CLEAN_LOG" -eq 1 ]; then
  rm -f "$LOG"
  echo "   已清理抓钥日志：${LOG}"
fi

echo
echo "-- 体检 ./wxr doctor --"
"$WXR" doctor || true

echo
echo "-- 等待 wxagent.dylib 就绪并执行发送自检 --"
if wait_agent_ping 30 "$WXPID"; then
  "$WXR" send --chat 文件传输助手 --text "wxr selftest" || true
else
  echo "提示：暂未连上 wxagent.dylib，可稍后手动运行 ./wxr agent ping"
fi

cat <<'TIP'

完成（完整模式）！现在 WeChat-wxr.app 已注入 wxagent.dylib 且配置已就绪，你可以直接用：
  ./wxr doctor                                    # 查看环境体检清单
  ./wxr chats                                     # 看会话列表
  ./wxr messages --chat 文件传输助手 --limit 10     # 看消息
  ./wxr sendapi                                   # 启动收发与协议服务 http://127.0.0.1:8779
  ./wxr web                                       # 启动历史记录 Web 界面 http://127.0.0.1:8777
  ./wxr mcp                                       # 启动 WeChat MCP Server（stdio）
TIP
