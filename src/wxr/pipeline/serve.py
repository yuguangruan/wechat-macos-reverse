#!/usr/bin/env python3
"""本地查看器：静态聊天记录 + 全局搜索。 用法: python3 serve.py [port]"""
import contextlib, datetime, json, pathlib, sqlite3, sys, urllib.parse
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from .. import config as _cfg

OUT = _cfg.export_dir().resolve()
PORT = int(sys.argv[1]) if len(sys.argv)>1 else 8765
with open(OUT/"chats.json", encoding="utf-8") as f:
    MAP = json.load(f)


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _is_allowed_static(rel_path: str) -> bool:
    rel = rel_path.lstrip("/")
    if rel in ("", "index.html", "moments.html"):
        return True
    p = pathlib.PurePosixPath(rel)
    if ".." in p.parts:
        return False
    return len(p.parts) == 2 and p.parts[0] == "chats" and p.suffix.lower() == ".html"


class H(SimpleHTTPRequestHandler):
    def __init__(self,*a,**k): super().__init__(*a, directory=str(OUT), **k)
    def log_message(self,*a): pass
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/search":
            return self.api_search(urllib.parse.parse_qs(u.query))
        if u.path == "/":
            self.path = "/index.html"
            u = urllib.parse.urlparse(self.path)
        if not _is_allowed_static(urllib.parse.unquote(u.path)):
            self.send_error(403, "Forbidden")
            return
        return super().do_GET()
    def api_search(self, qs):
        q = (qs.get("q",[""])[0] or "").strip()
        try:
            limit = max(1, min(int(qs.get("limit",["100"])[0]), 500))
        except ValueError:
            self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            body = json.dumps({"error": "invalid limit"}).encode()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        chat = qs.get("chat",[None])[0]
        sql = "select m.chat,m.local_id,m.ts,m.sender_name,m.direction,m.type,m.text,c.name from messages m join chats c on c.username=m.chat"
        args, where = [], []
        if q:
            where.append(r"m.text like ? escape '\'")
            args.append(f"%{_escape_like(q)}%")
        if chat: where.append("m.chat=?"); args.append(chat)
        if where: sql += " where " + " and ".join(where)
        sql += " order by m.ts desc limit ?"; args.append(limit)
        rows = []
        with contextlib.closing(sqlite3.connect(f"file:{OUT / 'wechat.db'}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            for r in db.execute(sql, args):
                fn = MAP.get(r["chat"], "")
                rows.append(dict(chat=r["chat"], name=r["name"], file=fn, mid=r["local_id"],
                                 ts=datetime.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d %H:%M"),
                                 sender=r["sender_name"], text=r["text"][:300],
                                 dir=r["direction"], type=r["type"]))
        body = json.dumps({"q":q,"count":len(rows),"rows":rows}, ensure_ascii=False).encode()
        self.send_response(200); self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)

print(f"http://127.0.0.1:{PORT}  (Ctrl-C 退出)")
srv = ThreadingHTTPServer(("127.0.0.1",PORT), H)
srv.daemon_threads = True
srv.serve_forever()
