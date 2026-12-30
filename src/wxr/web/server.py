#!/usr/bin/env python3
"""微信智能助手 · 本地服务（stdlib，无第三方依赖）。

  python3 server.py            # http://127.0.0.1:8777
  python3 server.py --port 9000

接口：
  GET  /                    页面
  GET  /api/status          微信/授权/模型 状态
  GET  /api/chats           会话列表
  GET  /api/messages?chat=&limit=&after=
  GET  /api/summary?chat=&days=&ai=0|1
  GET  /api/suggest?chat=   给最近对方消息生成回复建议
  POST /api/send            {chat, text, dry}
"""
import argparse, hmac, json, os, pathlib, re, sys, traceback, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import autoreply, core, llm

HERE = pathlib.Path(__file__).resolve().parent
UI = pathlib.Path(os.environ.get("WXR_WEB_UI") or (HERE / "ui.html"))
TOKEN = ""
CORS_ORIGIN = ""
MAX_BODY_BYTES = 16 * 1024 * 1024
_READONLY_AGENT_OPS = frozenset({"ping", "status", "resolve", "tree", "log", "capture"})
_MUTABLE_CFG_KEYS = frozenset({"autoreply", "channels", "watch", "llm"})
_SECRET_CFG_KEYS = frozenset({"key", "api_key", "wecom_webhook", "token", "secret", "password"})


def _redact_cfg(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if str(k).lower() in _SECRET_CFG_KEYS and v:
                out[k] = "***"
            else:
                out[k] = _redact_cfg(v)
        return out
    if isinstance(obj, list):
        return [_redact_cfg(x) for x in obj]
    return obj


def _parse_int(raw, default=None, *, min_val=None, max_val=None):
    if raw is None or raw == "":
        return default
    val = int(raw)
    if min_val is not None and val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


def _summary_local(chat, days=2):
    msgs = core.messages(chat, limit=400)
    if not msgs:
        return "这个会话没有可读消息。"
    import collections, time
    cut = time.time() - days * 86400
    recent = [m for m in msgs if m["ts"] >= cut] or msgs
    cnt = collections.Counter(m["from"] for m in recent)
    types = collections.Counter(m["type"] for m in recent)
    lines = [f"近 {days} 天 {len(recent)} 条：", ""]
    lines.append("· 发言：" + "，".join(f"{k} {v}" for k, v in cnt.most_common(6)))
    lines.append("· 类型：" + "，".join(f"{k} {v}" for k, v in types.most_common(5)))
    gaps = []
    for a, b in zip(recent, recent[1:]):
        if b["ts"] - a["ts"] > 3600 * 3:
            gaps.append(b["ts"])
    if gaps:
        import datetime as dt
        lines.append("· 断点：" + "，".join(dt.datetime.fromtimestamp(t).strftime("%m-%d %H:%M") for t in gaps[-4:]))
    txt = [m for m in recent if m["text"] and m["type"] == "文本"]
    if txt:
        lines += ["", "最近几句："]
        for m in txt[-8:]:
            who = "我" if m["mine"] else m["from"]
            lines.append(f"· {who}：{m['text'][:60]}")
    last = recent[-1]
    if not last["mine"]:
        lines += ["", f"等你回复：{last['text'][:60] or '[' + last['type'] + ']'}"]
    return "\n".join(lines)


def _summary_ai(chat, days=2):
    msgs = core.messages(chat, limit=120)
    if not msgs:
        return None
    convo = "\n".join(f"{'我' if m['mine'] else m['from']}: {m['text'] or '[' + m['type'] + ']'}" for m in msgs[-80:])
    prompt = ("下面是一段微信聊天记录。用中文给我一份 5 行以内的要点：谁在说什么事、"
              "有没有需要我回的消息、有没有时间/地点/金额这类硬信息。不要客套话。\n\n" + convo)
    try:
        return llm.chat(prompt, system="你是聊天记录整理助手，只输出要点，不加评论。")
    except Exception as e:
        return f"[模型不可用] {e}"


def _search(qtext, only_chat, days, limit):
    """在会话分表里做 LIKE 搜索；复用核心语义层实现。"""
    return core.search(qtext, only_chat, days, limit)


class H(BaseHTTPRequestHandler):
    server_version = "wxassist/1.0"

    def log_message(self, *a):
        pass

    def end_headers(self):
        # 仅在显式配置 CORS_ORIGIN 时返回 CORS 头，避免任意网页跨域读取聊天记录或发消息
        if CORS_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", CORS_ORIGIN)
            self.send_header("Access-Control-Allow-Headers", "content-type, x-wxr-token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        super().end_headers()

    def _authed(self, qs) -> bool:
        if not TOKEN:
            return True
        hdr = self.headers.get("X-WXR-Token")
        if isinstance(hdr, str) and hmac.compare_digest(hdr, TOKEN):
            return True
        vals = qs.get("token") or []
        cand = vals[0] if isinstance(vals, list) and vals else (vals if isinstance(vals, str) else "")
        if isinstance(cand, str) and hmac.compare_digest(cand, TOKEN):
            return True
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, text):
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        g = lambda k, d=None: (q.get(k) or [d])[0]
        try:
            if u.path in ("/", "/index.html"):
                return self._html(UI.read_text())
            if u.path.startswith("/api/") and not self._authed(q):
                return self._json({"error": "unauthorized"}, 401)
            if u.path == "/api/agent":
                from .. import agent as A
                op = g("op", "status")
                if op not in _READONLY_AGENT_OPS:
                    return self._json({"ok": False, "op": op, "error": "op not allowed via GET"}, 403)
                try:
                    return self._json({"ok": True, "op": op, "data": A.call(op, 20.0)})
                except A.AgentError as e:
                    return self._json({"ok": False, "op": op, "code": e.code, "error": str(e)})
            if u.path == "/api/status":
                ax = core.ax_status()
                try:
                    acct = core.account()
                    me_id = core.me()
                    configured = True
                except SystemExit:
                    acct = core.ACCOUNT
                    me_id = ""
                    configured = False
                return self._json({
                    "account": acct, "me": me_id, "configured": configured,
                    "trusted": ax["trusted"], "wechat_pid": ax["wechat_pid"],
                    "model": llm.status(),
                })
            if u.path == "/api/chats":
                return self._json({"chats": core.chat_list()})
            if u.path == "/api/messages":
                chat = g("chat") or ""
                if not chat:
                    return self._json({"error": "missing chat"}, 400)
                try:
                    after = _parse_int(g("after"))
                    lim = _parse_int(g("limit", "60"), 60, min_val=1, max_val=2000)
                except ValueError:
                    return self._json({"error": "invalid integer parameter"}, 400)
                msgs = core.messages(chat, limit=lim, after_ts=after)
                return self._json({"messages": msgs})
            if u.path == "/api/senders":
                chat = g("chat") or ""
                if not chat:
                    return self._json({"error": "missing chat"}, 400)
                try:
                    lim = _parse_int(g("limit", "20000"), 20000, min_val=1, max_val=50000)
                except ValueError:
                    return self._json({"error": "invalid integer parameter"}, 400)
                msgs = core.messages(chat, limit=lim)
                import collections
                c = collections.Counter(m["sender"] for m in msgs if m["sender"])
                disp = {}
                for m in msgs:
                    disp.setdefault(m["sender"], m["from"])
                rows = [{"wxid": k, "name": disp.get(k, k), "count": v} for k, v in c.most_common()]
                return self._json({"senders": rows, "total": len(msgs)})
            if u.path == "/api/search":
                qtext = (g("q") or "").strip()
                if not qtext:
                    return self._json({"error": "missing q"}, 400)
                only = g("chat") or ""
                try:
                    days = _parse_int(g("days", "90"), 90, min_val=1, max_val=3650)
                    lim = _parse_int(g("limit", "200"), 200, min_val=1, max_val=1000)
                except ValueError:
                    return self._json({"error": "invalid integer parameter"}, 400)
                return self._json({"hits": _search(qtext, only, days, lim)})
            if u.path == "/api/summary":
                chat = g("chat") or ""
                if not chat:
                    return self._json({"error": "missing chat"}, 400)
                try:
                    days = _parse_int(g("days", "2"), 2, min_val=1, max_val=365)
                except ValueError:
                    return self._json({"error": "invalid integer parameter"}, 400)
                if g("ai", "0") == "1":
                    t = _summary_ai(chat, days)
                    if t:
                        return self._json({"text": t, "ai": True})
                return self._json({"text": _summary_local(chat, days), "ai": False})
            if u.path == "/api/autoreply":
                ax = core.ax_status()
                return self._json({**autoreply.cfg(), "trusted": ax["trusted"]})
            if u.path == "/api/suggest":
                chat = g("chat") or ""
                msgs = core.messages(chat, limit=20)
                if not msgs:
                    return self._json({"suggestions": []})
                convo = "\n".join(f"{'我' if m['mine'] else m['from']}: {m['text'] or '[' + m['type'] + ']'}"
                                  for m in msgs[-14:])
                sugg = llm.suggest(convo)
                return self._json({"suggestions": sugg, "model": llm.status()})
            return self._json({"error": "not found"}, 404)
        except SystemExit as e:
            return self._json({"error": str(e)}, 409)
        except Exception:
            traceback.print_exc()
            return self._json({"error": "internal"}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if not self._authed(q):
            return self._json({"error": "unauthorized"}, 401)
        raw_cl = self.headers.get("Content-Length") or "0"
        try:
            n = int(raw_cl)
        except ValueError:
            return self._json({"error": "invalid content-length"}, 400)
        if n < 0:
            return self._json({"error": "invalid content-length"}, 400)
        if n > MAX_BODY_BYTES:
            return self._json({"error": "payload too large"}, 413)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"error": "bad json"}, 400)
        if not isinstance(data, dict):
            return self._json({"error": "json object required"}, 400)
        try:
            if u.path == "/api/send":
                chat = data.get("chat") or ""
                text = (data.get("text") or "").strip()
                if not chat or not text:
                    return self._json({"error": "missing chat/text"}, 400)
                return self._json(core.send(chat, text, dry=bool(data.get("dry"))))
            if u.path == "/api/autoreply":
                return self._json({"ok": True, **autoreply.set_state(
                    enabled=data.get("enabled"), dry_run=data.get("dry_run"),
                    chat=data.get("chat"), on=data.get("on"))})
            if u.path == "/api/config":
                c = core.cfg()
                filtered = {k: v for k, v in data.items() if k in _MUTABLE_CFG_KEYS}
                ignored = [k for k in data.keys() if k not in _MUTABLE_CFG_KEYS]
                if not filtered and ignored:
                    return self._json({"ok": False, "error": f"disallowed config keys: {', '.join(ignored)}"}, 400)
                c.update(filtered)
                core.save_cfg(c)
                return self._json({"ok": True, "config": _redact_cfg(c)})
            return self._json({"error": "not found"}, 404)
        except SystemExit as e:
            return self._json({"error": str(e)}, 409)
        except Exception:
            traceback.print_exc()
            return self._json({"error": "internal"}, 500)


def main():
    global UI, TOKEN, CORS_ORIGIN
    ap = argparse.ArgumentParser(description="微信智能助手 Web 服务（默认 127.0.0.1:8777）")
    ap.add_argument("--port", type=int, default=int(os.environ.get("WXR_WEB_PORT") or 8777))
    ap.add_argument("--host", default=os.environ.get("WXR_WEB_HOST") or "127.0.0.1")
    ap.add_argument("--token", default="", help="访问令牌（X-WXR-Token / ?token=；默认空）")
    ap.add_argument("--cors", nargs="?", const="*", default="",
                    help="启用 CORS 白名单来源（默认关闭，不返回 *）")
    ap.add_argument("--ui", default="", help="覆盖前端 HTML 路径（也可用 WXR_WEB_UI）")
    a = ap.parse_args()
    TOKEN = a.token or os.environ.get("WXR_WEB_TOKEN") or os.environ.get("WXR_TOKEN") or ""
    cors_val = a.cors or os.environ.get("WXR_WEB_CORS") or os.environ.get("WXR_CORS_ORIGIN") or ""
    if not cors_val and os.environ.get("WXR_CORS", "") in ("1", "true", "yes"):
        cors_val = "*"
    CORS_ORIGIN = cors_val
    if a.ui:
        UI = pathlib.Path(a.ui)
    autoreply.start()
    srv = ThreadingHTTPServer((a.host, a.port), H)
    srv.daemon_threads = True
    print(f"wxr web（历史助手）→ http://{a.host}:{a.port}  (UI: {UI})", flush=True)
    if TOKEN:
        print("已启用 token（X-WXR-Token / ?token=）", flush=True)
    if CORS_ORIGIN:
        print(f"已启用 CORS → {CORS_ORIGIN}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
