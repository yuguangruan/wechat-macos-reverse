"""wxr 命令行入口。

    wxr setup [--mode full|keyless] [--check-only] [--clean-log]  一键引导
    wxr init [--account <wxid>] --key <64hex|@stdin>              写配置并当场验证
    wxr init --from-wxkeys [--clean-log]                          从 wxkeys.log 自动匹配并写入配置
    wxr status / wxr doctor                                       体检：系统 / 微信 / 工具 / agent / 配置 / LLM
    wxr chats                                                     会话列表
    wxr messages --chat <名字> [--limit N]    消息
    wxr search -q <关键词>                     全库搜索

    wxr ask ...       按「谁 + 时间 + 谁说的」查并总结（同 chatquery）
    wxr digest ...    某天「我参与过」的日报
    wxr watch ...     增量监听新消息
    wxr daily ...     当日统计
    wxr skill         用聊天记录生成回复风格 skill
    wxr web ...       本地助手服务 + 页面（:8777）

    wxr export        解密全部库 + 汇总成 export/wechat.db
    wxr html          生成可离线浏览的静态页
    wxr persona       语言画像（统计 + prompt）
    wxr serve         静态页 + 搜索服务（:8765）
    wxr sendapi       收发服务 + 控制台（:8779）
    wxr mcp           WeChat MCP Server（stdio / :8780，桥接 :8779）
    wxr media         .dat V1/V2 图片解密 + WXGF / Opus 语音转码

    wxr agent <op>    进程内 agent：ping / status / locate / resolve / hook / capture / tree / log
    wxr send --chat <名字> --text <正文>   发消息（走 agent，进程内槽调用）
    wxr pipeline <name> [args...]   直接跑任一 pipeline 模块
"""
from __future__ import annotations

import argparse
import os
import datetime as _dt
import pathlib
import platform
import plistlib
import re
import runpy
import json
import subprocess
import sys

from . import config as cfg

PIPELINES = {"export", "build_export", "gen_html", "gen_moments", "serve",
             "persona_build", "persona_gen", "viz"}

DELEGATES = {
    "ask": "wxr.chatquery",
    "digest": "wxr.digest",
    "watch": "wxr.watcher",
    "media": "wxr.media",
    "daily": "wxr.daily",
    "skill": "wxr.make_skill",
    "web": "wxr.web.server",
    "sendapi": "wxr.sendapi",
    "mcp": "wxr.mcp",
    "serve": "wxr.pipeline.serve",
}


def _delegate(module: str, argv: list[str]) -> None:
    """把参数原样交给某个模块的 __main__。"""
    old = sys.argv
    sys.argv = [module] + argv
    try:
        runpy.run_module(module, run_name="__main__")
    finally:
        sys.argv = old


def _mask(s: str) -> str:
    return f"{s[:4]}…{s[-4:]}" if len(s) > 12 else "***"


# ---------------------------------------------------------------- 命令

_WXKEYS_RE = re.compile(
    r"PBKDF2[^\n]*\bpwlen=32\b[^\n]*\brounds=256000\b[^\n]*\n\s*pw=([0-9a-fA-F]{64})\b"
)


def _default_wxkeys_log() -> pathlib.Path:
    tmp = os.environ.get("TMPDIR") or "/tmp/"
    return pathlib.Path(tmp) / "wxkeys.log"


def _extract_wxkey_candidates(log_path: pathlib.Path) -> list[str]:
    text = log_path.read_text(encoding="utf-8", errors="ignore")
    seen: list[str] = []
    for m in _WXKEYS_RE.finditer(text):
        k = m.group(1).lower()
        if k not in seen:
            seen.append(k)
    return seen


def _detect_account_for_key(key_hex: str) -> str:
    """调用 wx.detect_account(key) 自动匹配账号目录；失败时抛 ValueError。"""
    from . import wx
    fn = getattr(wx, "detect_account", None)
    if fn is None:
        raise ValueError("当前版本缺少 wx.detect_account，请显式传入 --account <wxid>")
    res = fn(key_hex)
    if isinstance(res, str) and res:
        return res
    if isinstance(res, (list, tuple)):
        if len(res) == 1 and res[0]:
            return str(res[0])
        if len(res) > 1:
            raise ValueError(f"密钥匹配到多个账号目录（{', '.join(map(str, res))}），请显式传入 --account")
    raise ValueError("未能用该密钥匹配到任何本地账号目录（请检查终端 TCC 完全磁盘访问权限或确认已登录）")


def cmd_setup(a) -> int:
    if a.check_only:
        return cmd_status(a)
    script = cfg.ROOT / "tools" / "setup-all.sh"
    if not script.is_file():
        print(f"错误：找不到引导脚本 {script}", file=sys.stderr)
        return 1
    cmd = ["bash", str(script), "--mode", a.mode]
    if a.clean_log:
        cmd.append("--clean-log")
    return subprocess.run(cmd).returncode


def cmd_init(a) -> int:
    from . import wx

    c = cfg.load()
    key_val: str | None = None
    acc_val: str | None = (a.account or "").strip() or None
    used_log: pathlib.Path | None = None

    if getattr(a, "from_wxkeys", False):
        log_path = pathlib.Path(a.wxkeys_log).expanduser() if getattr(a, "wxkeys_log", None) else _default_wxkeys_log()
        if not log_path.is_file():
            print(f"错误：找不到抓钥日志 {log_path}（请先运行 ./wxr setup 或 bash tools/agent-launch.sh 并登录）", file=sys.stderr)
            return 1
        try:
            cands = _extract_wxkey_candidates(log_path)
        except OSError as exc:
            print(f"错误：无法读取 {log_path}：{exc}", file=sys.stderr)
            return 1
        if not cands:
            print(f"错误：{log_path} 中未找到 rounds=256000 的 64 位候选密钥", file=sys.stderr)
            return 1
        used_log = log_path
        matched_key = None
        matched_acc = None
        for cand in cands:
            if acc_val:
                db = cfg.dbdir(acc_val) / "session/session.db"
                try:
                    if db.exists():
                        wx.q(db, "select count(*) from sqlite_master", cand)
                        matched_key, matched_acc = cand, acc_val
                        break
                except (SystemExit, OSError, PermissionError, RuntimeError):
                    continue
            else:
                try:
                    det = _detect_account_for_key(cand)
                    matched_key, matched_acc = cand, det
                    break
                except (ValueError, LookupError, PermissionError, OSError, SystemExit):
                    continue
        if not matched_key:
            print(
                f"错误：已检查 {len(cands)} 个候选密钥，但均未能匹配本地微信账号目录"
                "（请确认终端拥有完全磁盘访问权限，或显式传入 --account）",
                file=sys.stderr,
            )
            return 1
        key_val = matched_key
        acc_val = matched_acc
    elif a.key:
        if a.key == "@stdin":
            k = sys.stdin.readline().strip()
            if not k:
                print("错误：--key @stdin 未读到密钥", file=sys.stderr)
                return 2
            key_val = k
        else:
            key_val = a.key.strip()

    if key_val is not None:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", key_val):
            print("错误：密钥必须是 64 位十六进制字符串", file=sys.stderr)
            return 2
        key_val = key_val.lower()

    if key_val and not acc_val and not c.get("account"):
        try:
            acc_val = _detect_account_for_key(key_val)
            print(f"自动匹配账号：{acc_val}")
        except (ValueError, LookupError, PermissionError, OSError, SystemExit) as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1

    final_acc = acc_val or c.get("account")
    final_key = key_val or c.get("key")
    if not final_acc and not final_key:
        print("错误：请传入 --key <64hex|@stdin> 或 --from-wxkeys（查看用法：./wxr init --help）", file=sys.stderr)
        return 2

    verified_objs: str | None = None
    if a.verify and final_acc and final_key:
        db = cfg.dbdir(final_acc) / "session/session.db"
        try:
            if not db.exists():
                print(f"  ⚠ 找不到 {db}", file=sys.stderr)
                return 1
            verified_objs = wx.q(db, "select count(*) from sqlite_master", final_key)[0][0]
        except (OSError, PermissionError, RuntimeError, SystemExit, IndexError) as exc:
            print(f"错误：密钥验证失败（未写入配置）：{exc}", file=sys.stderr)
            return 1

    if acc_val:
        c["account"] = acc_val
    if key_val:
        c["key"] = key_val

    p = cfg.save(c)
    print(f"写入 {p}（0600）")
    print(f"  account = {c.get('account')}")
    print(f"  key     = {_mask(c.get('key') or '')}")

    if verified_objs is not None:
        print(f"  验证：session.db 读出 {verified_objs} 个对象 → 密钥可用")

    if used_log and getattr(a, "clean_log", False):
        try:
            used_log.unlink(missing_ok=True)
            print(f"  已清理抓钥日志：{used_log}")
        except OSError as exc:
            print(f"  ⚠ 清理日志失败（{used_log}）：{exc}")
    return 0


def _read_app_version(app_path: pathlib.Path) -> str:
    """读取 macOS .app Info.plist 版本号；无权限或缺失时返回空串。"""
    plist = app_path / "Contents" / "Info.plist"
    try:
        if not plist.is_file():
            return ""
        info = plistlib.loads(plist.read_bytes())
        short = str(info.get("CFBundleShortVersionString") or "").strip()
        build = str(info.get("CFBundleVersion") or "").strip()
        if short and build and build != short:
            return f"{short} ({build})"
        return short or build
    except (OSError, plistlib.InvalidFileException, ValueError):
        return ""


def _safe_exists(path: pathlib.Path) -> tuple[bool, bool]:
    """返回 (exists, readable_ok)；TCC 拒绝访问时返回 (False, False)。"""
    try:
        return path.exists(), True
    except (PermissionError, OSError):
        return False, False


def cmd_status(a) -> int:
    from . import agent as A

    next_steps: list[str] = []

    print("== wxr 环境体检（doctor / status）==")

    # 1. macOS 架构
    arch = platform.machine() or "unknown"
    os_ver = platform.mac_ver()[0] or platform.platform()
    arch_mark = "✓" if arch in ("arm64", "arm64e") else "⚠"
    arch_note = "" if arch in ("arm64", "arm64e") else "（wxagent.dylib 默认编译为 arm64）"
    print(f"系统架构   {arch_mark} macOS {os_ver} / {arch}{arch_note}")

    # 2. 微信版本与副本
    wx_orig = pathlib.Path("/Applications/WeChat.app")
    wx_orig_exists, wx_orig_ok = _safe_exists(wx_orig)
    if wx_orig_exists:
        ver = _read_app_version(wx_orig)
        print(f"微信原版   ✓ {wx_orig}" + (f" v{ver}" if ver else "（未读取到版本号）"))
    elif not wx_orig_ok:
        print(f"微信原版   ⚠ 无法访问 {wx_orig}")
    else:
        print(f"微信原版   ✗ 未找到 {wx_orig}（请先安装微信 macOS 4.x）")

    wx_clone = pathlib.Path(os.environ.get("WXR_APP") or (pathlib.Path.home() / "Applications/WeChat-wxr.app"))
    wx_clone_exists, wx_clone_ok = _safe_exists(wx_clone)
    if wx_clone_exists:
        cver = _read_app_version(wx_clone)
        print(f"微信副本   ✓ {wx_clone}" + (f" v{cver}" if cver else ""))
    elif not wx_clone_ok:
        print(f"微信副本   ⚠ 无法访问 {wx_clone}（检查终端权限）")
    else:
        print(f"微信副本   ✗ 未创建 {wx_clone} → bash tools/agent-install.sh")
        next_steps.append("bash tools/agent-install.sh   # 复制并重签 WeChat-wxr.app")

    # 3. 原生工具
    build_dir = cfg.ROOT / "build"
    bins = [
        ("wxq", "只读查询 DB"),
        ("wxdec", "整库解密"),
        ("wxagent.dylib", "进程内收发 agent"),
        ("wxhook.dylib", "抓钥 hook"),
    ]
    missing_bins: list[str] = []
    bin_parts: list[str] = []
    for name, _desc in bins:
        ok, _ = _safe_exists(build_dir / name)
        if not ok:
            missing_bins.append(name)
        bin_parts.append(f"{name}{'✓' if ok else '✗'}")
    if not missing_bins:
        print(f"原生工具   ✓ {'  '.join(bin_parts)}")
    else:
        print(f"原生工具   ✗ {'  '.join(bin_parts)} → make tools")
        if missing_bins == ["wxagent.dylib"]:
            next_steps.append("make agent   # 编译 wxagent.dylib")
        else:
            next_steps.append("make tools   # 编译 wxq / wxdec / wxsql / wxhook.dylib / wxagent.dylib")

    # 4. 实时 wxagent.dylib socket 状态
    agent_online = False
    try:
        sock = A.sock_path()
        avail = A.available()
    except (PermissionError, OSError) as exc:
        sock = None
        avail = False
        print(f"Agent 服务 ⚠ 无法访问 socket 目录（{exc}）→ 检查终端 TCC/完全磁盘访问权限")
    else:
        if avail:
            try:
                ping_info = A.call("ping", timeout=1.5)
                agent_online = True
                pid = ping_info.get("pid", "?")
                ver = ping_info.get("version") or ping_info.get("wechat_version") or ""
                ver_s = f" 微信 {ver}" if ver else ""
                print(f"Agent 服务 ✓ 在线（pid={pid}{ver_s}，socket={sock}）")
            except (A.AgentError, OSError, PermissionError) as exc:
                print(f"Agent 服务 ⚠ socket 存在但未响应：{exc}（{sock}）→ make agent-run")
                next_steps.append("make agent-run   # 重启 WeChat-wxr.app 并注入 wxagent.dylib")
        else:
            print(f"Agent 服务 ✗ 未运行（socket={sock}）→ make setup-keyless 或 make agent-run")
            next_steps.append("make setup-keyless   # 免密钥模式启动 wxagent.dylib")

    # 5. 配置文件 / 账号 / 密钥 / 数据目录（含 TCC 容错）
    cfg_ok = False
    cfg_path = cfg.config_path()
    try:
        c = cfg.load()
        cfg_exists, cfg_readable = _safe_exists(cfg_path)
        if cfg_exists:
            print(f"配置文件   ✓ {cfg_path}")
        elif not cfg_readable:
            print(f"配置文件   ⚠ 无法读取 {cfg_path}")
        else:
            print(f"配置文件   ✗ 未创建 {cfg_path} → make setup 或 ./wxr init --account <wxid> --key @stdin")
        _ = c  # 保留以触发 JSON 校验
    except (SystemExit, OSError, PermissionError) as exc:
        print(f"配置文件   ✗ 读取失败：{exc}")

    acct = ""
    try:
        acct = cfg.account()
        src = "环境变量" if os.environ.get("WXR_ACCOUNT") else "配置"
        print(f"账号       ✓ {acct}（{src}）")
    except (SystemExit, OSError, PermissionError):
        print("账号       ✗ 未配置 → make setup 或 ./wxr init --account <wxid> --key @stdin")

    has_key = False
    try:
        k = cfg.key(acct or None)
        has_key = bool(k)
        src_k = "环境变量" if os.environ.get("WXR_DB_KEY") else "配置"
        print(f"主密钥     ✓ {_mask(k)}（{src_k}，已脱敏）")
    except (SystemExit, OSError, PermissionError):
        print("主密钥     ✗ 未配置 → make setup（全量模式抓钥，免密钥收发可跳过）")
        next_steps.append("make setup   # 完整模式：抓钥 + 匹配账号 + ./wxr init")

    if acct:
        try:
            db_dir = cfg.dbdir(acct)
            sess_db = db_dir / "session/session.db"
            sess_exists, sess_ok = _safe_exists(sess_db)
            if sess_exists:
                print(f"微信数据库 ✓ {sess_db}")
                cfg_ok = has_key
            elif not sess_ok:
                print(f"微信数据库 ⚠ 无权访问 {db_dir}（macOS TCC）")
                next_steps.append("系统设置 → 隐私与安全性 → 完全磁盘访问权限，勾选当前终端后重试")
            else:
                print(f"微信数据库 ✗ 未找到 {sess_db}（确认账号目录或终端 TCC 权限）")
        except (PermissionError, OSError) as exc:
            print(f"微信数据库 ⚠ 无法检查账号目录：{exc}（检查终端 TCC 权限）")
    else:
        wf = cfg.WECHAT_FILES
        wf_exists, wf_ok = _safe_exists(wf)
        if not wf_ok:
            print(f"微信数据目录 ⚠ 无权访问 {wf}（macOS TCC）")
            next_steps.append("系统设置 → 隐私与安全性 → 完全磁盘访问权限，勾选当前终端后重试")
        elif wf_exists:
            print(f"微信数据目录 ✓ {wf}")
        else:
            print(f"微信数据目录 ⚠ 未找到 {wf}（确认微信已登录过）")

    # 6. 汇总库 & 状态目录
    try:
        edb = cfg.export_db()
        edb_exists, edb_ok = _safe_exists(edb)
        if edb_exists:
            print(f"汇总库     ✓ {edb}（{edb.stat().st_size // 1048576} MB）")
        elif not edb_ok:
            print(f"汇总库     ⚠ 无法访问 {edb}")
        else:
            print(f"汇总库     ✗ 未导出 {edb} → ./wxr export（离线搜索/HTML/AI 画像可选）")
    except (SystemExit, OSError, PermissionError) as exc:
        print(f"汇总库     ⚠ 检查失败：{exc}")

    try:
        print(f"状态目录   ✓ {cfg.state_dir()}")
    except (OSError, PermissionError) as exc:
        print(f"状态目录   ⚠ 不可用：{exc}")

    # 7. LLM 状态
    try:
        from . import llm
        st = llm.status()
        if st.get("ok"):
            print(f"LLM 模型   ✓ {st.get('model')} @ {st.get('provider')}")
        else:
            print(f"LLM 模型   ⚠ 未就绪（{st.get('provider') or '未配置'} / {st.get('model') or '-'}；仅 AI 总结/草稿需要）")
    except Exception as exc:  # 没配模型不影响其它功能
        print(f"LLM 模型   ⚠ 不可用（{exc}；仅 AI 总结/草稿需要）")

    # 8. 总结
    print()
    mode_a = "就绪" if agent_online else "未就绪"
    mode_b = "就绪" if (cfg_ok and "wxq" not in missing_bins) else "未就绪"
    print(f"能力概览：模式 A（免密钥收发/Webhook/MCP）= {mode_a} ｜ 模式 B（历史库/搜索/导出/Web）= {mode_b}")
    if next_steps:
        seen: list[str] = []
        for s in next_steps:
            if s not in seen:
                seen.append(s)
        print("建议下一步：")
        for s in seen:
            print(f"  {s}")
    return 0


def cmd_chats(a) -> int:
    from . import core
    rows = core.chat_list()
    for c in rows[:a.limit]:
        print(f"{c['name'][:32]:34} {c['kind']:6} {c['unread']:>3}  {c.get('summary') or ''}"[:140])
    print(f"\n共 {len(rows)} 个会话")
    return 0


def cmd_messages(a) -> int:
    from . import chatquery, core
    chat = chatquery.resolve(a.chat)
    if not chat:
        print(f"没找到会话：{a.chat}")
        return 1
    for m in core.messages(chat["username"], limit=a.limit):
        who = "我" if m["mine"] else (m["sender"] or m["from"])
        t = _dt.datetime.fromtimestamp(m["ts"]).strftime("%m-%d %H:%M")
        body = m["text"] or f"[{m.get('type') or '消息'}]"
        print(f"[{t}] {who}: {body}"[:200])
    return 0


def cmd_search(a) -> int:
    from .core import search as _search
    rows = _search(a.q, None, a.days, a.limit)
    for r in rows:
        t = _dt.datetime.fromtimestamp(r["ts"]).strftime("%m-%d %H:%M") if r.get("ts") else ""
        print(f"{(r.get('chat_name') or r.get('name') or r.get('chat') or ''):22} [{t}] {r['text']}"[:180])
    print(f"\n{len(rows)} 条")
    return 0


def cmd_export(a) -> int:
    _delegate("wxr.pipeline.export", [])
    _delegate("wxr.pipeline.build_export", [])
    return 0


def cmd_html(a) -> int:
    _delegate("wxr.pipeline.gen_html", [])
    if not a.no_moments:
        _delegate("wxr.pipeline.gen_moments", [])
    print(f"打开：{cfg.export_dir()/'index.html'}")
    return 0


def cmd_persona(a) -> int:
    _delegate("wxr.pipeline.persona_build", [])
    _delegate("wxr.pipeline.persona_gen", [])
    if a.viz:
        _delegate("wxr.pipeline.viz", [])
        print(f"页面：{cfg.data_dir()/'persona/index.html'}")
    return 0


def cmd_agent(a) -> int:
    from . import agent as A
    op = a.op
    try:
        if op == "send":
            d = A.send(a.chat or "", a.text or "", dry=a.dry, action=a.action,
                       switch_chat=bool(a.switch_chat))
        else:
            d = A.call(op, timeout=a.timeout)
    except A.AgentError as e:
        print(f"agent[{op}] 失败（code={e.code}）：{e}")
        if e.code == 7:
            print("提示：dylib 注入后需要重启微信；见 docs/SEND_DESIGN.md §9")
        return 2
    print(json.dumps(d, ensure_ascii=False, indent=2))
    return 0


def cmd_send(a) -> int:
    use_advanced = any([
        getattr(a, "via", None),
        getattr(a, "at", None),
        getattr(a, "reply_to", None),
        getattr(a, "quote_prefix", False),
        getattr(a, "split_long", False),
        getattr(a, "idempotency_key", None),
    ])
    if use_advanced:
        from . import sendapi
        payload: dict = {"chat": a.chat, "text": a.text, "dry": bool(a.dry)}
        if a.via:
            payload["via"] = a.via
        if a.at:
            payload["at_list"] = [x.strip() for x in a.at.split(",") if x.strip()]
        if a.reply_to:
            payload["reply_to"] = a.reply_to
        if a.quote_prefix:
            payload["quote_fallback"] = True
        if a.split_long:
            payload["split_long"] = True
            payload["max_chars"] = int(a.max_chars)
        if a.idempotency_key:
            payload["client_request_id"] = a.idempotency_key
        out, code, _ra = sendapi._execute_send_one(payload)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if code < 400 and out.get("ok") else 1
    from . import core
    r = core.send(a.chat, a.text, dry=a.dry)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


def cmd_pipeline(a) -> int:
    if a.name not in PIPELINES:
        print(f"未知 pipeline：{a.name}（可选：{', '.join(sorted(PIPELINES))}）")
        return 2
    _delegate(f"wxr.pipeline.{a.name}", a.rest)
    return 0


# ---------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wxr", description="WeChat macOS 本地数据工具包")
    sub = p.add_subparsers(dest="cmd")

    def add(name, fn, help_, **kw):
        s = sub.add_parser(name, help=help_)
        s.set_defaults(fn=fn)
        return s

    s = add("setup", cmd_setup, "一键引导环境（调用 tools/setup-all.sh）")
    s.add_argument("--mode", choices=["full", "keyless"], default="full", help="full=抓钥全量模式 / keyless=免密钥收发模式")
    s.add_argument("--check-only", action="store_true", help="仅运行环境体检（等同 ./wxr doctor），不启动微信")
    s.add_argument("--clean-log", action="store_true", help="抓钥并写入配置后删除 wxkeys.log")

    s = add("init", cmd_init, "写配置并验证密钥（支持自动匹配账号与 --from-wxkeys）")
    s.add_argument("--account", help="账号目录名（省略时自动通过密钥匹配）")
    s.add_argument("--key", help="64 位十六进制密钥，或 @stdin 从标准输入读取")
    s.add_argument("--from-wxkeys", action="store_true", help="从 wxkeys.log 自动提取候选密钥并匹配账号")
    s.add_argument("--wxkeys-log", help="自定义 wxkeys.log 路径（默认 ${TMPDIR}wxkeys.log）")
    s.add_argument("--clean-log", action="store_true", help="配合 --from-wxkeys 在成功后删除 wxkeys.log")
    s.add_argument("--no-verify", dest="verify", action="store_false")

    add("status", cmd_status, "体检（同 doctor）")
    add("doctor", cmd_status, "新手友好环境体检清单（status 别名）")

    s = add("chats", cmd_chats, "会话列表")
    s.add_argument("--limit", type=int, default=50)

    s = add("messages", cmd_messages, "看某个会话的消息")
    s.add_argument("--chat", required=True)
    s.add_argument("--limit", type=int, default=40)

    s = add("search", cmd_search, "全库搜索")
    s.add_argument("-q", "--query", dest="q", required=True)
    s.add_argument("--days", type=int, default=90)
    s.add_argument("--limit", type=int, default=50)

    s = add("agent", cmd_agent, "进程内 agent（需注入 dylib）")
    s.add_argument("op", choices=["ping", "status", "locate", "resolve", "hook", "capture", "tree", "log", "send"])
    s.add_argument("--chat")
    s.add_argument("--text")
    s.add_argument("--dry", action="store_true")
    s.add_argument("--switch-chat", action="store_true")
    s.add_argument("--action", type=int, default=0)
    s.add_argument("--timeout", type=float, default=20.0)

    s = add("send", cmd_send, "发消息（agent 优先，支持 --via/--at/--reply-to/--split-long/--idempotency-key）")
    s.add_argument("--chat", required=True)
    s.add_argument("--text", required=True)
    s.add_argument("--dry", action="store_true")
    s.add_argument("--via", choices=["core", "cgi", "auto", "slot", "key"], help="指定发送通道（默认 core）")
    s.add_argument("--at", help="群 @ 提及 wxid 列表（逗号分隔，支持 notify@all）")
    s.add_argument("--reply-to", help="要引用的 64 位 new_msg_id")
    s.add_argument("--quote-prefix", action="store_true", help="显式降级为文本引用前缀发送")
    s.add_argument("--split-long", action="store_true", help="长文本安全自动分片发送")
    s.add_argument("--max-chars", type=int, default=2000, help="分片单块字符上限（默认 2000，范围 100-8000）")
    s.add_argument("--idempotency-key", help="幂等去重键（client_request_id）")

    s = add("export", cmd_export, "解密全部库并汇总")
    s = add("html", cmd_html, "生成静态聊天页")
    s.add_argument("--no-moments", action="store_true")

    s = add("persona", cmd_persona, "语言画像")
    s.add_argument("--viz", action="store_true", help="额外生成可视化页面")

    s = add("pipeline", cmd_pipeline, "直接跑 pipeline 模块")
    s.add_argument("name")
    s.add_argument("rest", nargs=argparse.REMAINDER)

    # 这些命令的参数原样转发给模块自己的 CLI（不走 argparse，避免吃掉 --who 之类）
    for name, help_ in [("ask", "按人+时间查记录并总结"),
                        ("digest", "某天我参与过的日报"),
                        ("watch", "增量监听新消息"),
                        ("daily", "当日统计"),
                        ("skill", "生成回复风格 skill"),
                        ("web", "本地助手服务 :8777"),
                        ("sendapi", "收发服务 :8779（发消息 / 订阅新消息）"),
                        ("mcp", "WeChat MCP Server（stdio / :8780）"),
                        ("media", ".dat 图片解密与 WXGF/Opus 媒体转码"),
                        ("serve", "静态页搜索服务 :8765")]:
        sub.add_parser(name, help=help_, add_help=False)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in DELEGATES:
        _delegate(DELEGATES[argv[0]], argv[1:])
        return 0
    if not argv or argv[0] in ("-h", "--help"):
        build_parser().print_help()
        return 0
    a = build_parser().parse_args(argv)
    if not getattr(a, "fn", None):
        build_parser().print_help()
        return 0
    return a.fn(a) or 0


if __name__ == "__main__":
    raise SystemExit(main())
