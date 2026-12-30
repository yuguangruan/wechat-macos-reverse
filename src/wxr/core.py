"""微信智能助手的数据层：读本地库（快照+解密）、发消息（WxAgent）。

读：APFS clone 一份 db_storage 快照，用 wxq 解密查询，不碰运行中文件。
写：进程外调 WxAgent.app 模拟按键（需要辅助功能授权）。
"""
import hashlib, json, os, pathlib, re, sqlite3, subprocess, sys, tempfile, threading, time
import html as _html

from . import config as _cfg
from . import wx

HERE = _cfg.ROOT
ROOT = _cfg.ROOT
ACCOUNT = os.environ.get("WX_ACCOUNT") or ""


def account() -> str:
    """惰性解析：环境变量 → 配置 → 报错。"""
    return ACCOUNT or _cfg.account()
WXAPP = _cfg.wxapp()
WXAGENT = WXAPP / "Contents" / "MacOS" / "wxagent"
CFG_PATH = _cfg.config_path()

CACHE_TTL = 60.0
SNAP_TTL = 1.0
_ZSTD_SCAN_LIMIT = 500
_SHARD_RE = re.compile(r"^message_(\d+)\.db$")

_inline_lock = threading.Lock()
_cache_lock = threading.RLock()
_cache = {
    "dir": None,
    "ts": 0.0,
    "shards": [],
    "tables": None,
    "tables_ts": 0.0,
    "table_map": None,
    "id2user": {},
}
_lock_ts = 0.0

TYPE_TAG = {1: "文本", 3: "图片", 34: "语音", 43: "视频", 47: "表情", 48: "位置", 49: "卡片", 50: "通话", 10000: "系统"}


def _clear_cache():
    """清空内存缓存（快照路径、表映射、per-shard Name2Id、联系人）。"""
    with _cache_lock:
        _cache.update(dir=None, ts=0.0, shards=[], tables=None, tables_ts=0.0, table_map=None, id2user={})
        _names.update(ts=0.0, v={})
        _contacts.update(ts=0.0, v=[])


def cfg():
    try:
        return dict(_cfg.load())
    except (Exception, SystemExit):
        return {}


def save_cfg(c):
    _cfg.save(c)


def _list_message_shards(msg_dir: pathlib.Path) -> list[pathlib.Path]:
    if not msg_dir.exists():
        return []
    found = []
    for p in msg_dir.iterdir():
        m = _SHARD_RE.match(p.name)
        if m and p.is_file():
            found.append((int(m.group(1)), p.name, p))
    found.sort(key=lambda x: (x[0], x[1]))
    return [p for _, _, p in found]


def _snap():
    with _cache_lock:
        now = time.time()
        if _cache["dir"] and now - _cache["ts"] < SNAP_TTL and _cache["shards"]:
            return _cache["dir"]
        msg_dir = wx.dbdir(account()) / "message"
        src_shards = _list_message_shards(msg_dir)
        if not src_shards:
            src_shards = [msg_dir / "message_0.db"]
        paths = []
        for s in src_shards:
            paths.extend([s, pathlib.Path(str(s) + "-wal"), pathlib.Path(str(s) + "-shm")])
        d = wx.snapshot(paths, dest=f"/tmp/wxassist_{os.getpid()}")
        snap_shards = [d / s.name for s in src_shards]
        old_names = [p.name for p in _cache["shards"]]
        new_names = [p.name for p in snap_shards]
        _cache.update(dir=d, ts=now, shards=snap_shards)
        if old_names != new_names:
            _cache["tables"] = None
            _cache["tables_ts"] = 0.0
            _cache["table_map"] = None
            valid_keys = {str(p) for p in snap_shards}
            for k in list(_cache["id2user"].keys()):
                if k not in valid_keys:
                    _cache["id2user"].pop(k, None)
        return d


def _msgdbs() -> list[pathlib.Path]:
    with _cache_lock:
        _snap()
        return list(_cache["shards"])


def _msgdb(table_or_username=None) -> pathlib.Path:
    if table_or_username:
        t = table_or_username if table_or_username.startswith("Msg_") else table_of(table_or_username)
        if t:
            shards = _shards_of(t)
            if shards:
                return shards[0]
    return _msgdbs()[0]


def _key():
    return wx.my_key(account())


def _ensure_tables():
    with _cache_lock:
        now = time.time()
        shards = _msgdbs()
        if (
            _cache["tables"] is not None
            and _cache["table_map"] is not None
            and now - _cache["tables_ts"] < CACHE_TTL
        ):
            return _cache["tables"], _cache["table_map"]
        key = _key()
        tables = set()
        tmap: dict[str, list[pathlib.Path]] = {}
        multi = len(shards) > 1
        for db in shards:
            if multi and not db.exists():
                continue
            rows = wx.q(db, "select name from sqlite_master where type='table' and name like 'Msg_%'", key)
            for r in rows:
                if not r or not r[0]:
                    continue
                tname = r[0]
                tables.add(tname)
                tmap.setdefault(tname, []).append(db)
        _cache["tables"] = tables
        _cache["table_map"] = tmap
        _cache["tables_ts"] = now
        return tables, tmap


def _shards_of(table_name: str) -> list[pathlib.Path]:
    _, tmap = _ensure_tables()
    return list(tmap.get(table_name) or [])


def table_of(username):
    """Msg_<md5(username)>，不存在返回 None。"""
    t = "Msg_" + hashlib.md5(username.encode()).hexdigest()
    tables, _ = _ensure_tables()
    return t if t in tables else None


def _id2user(db_path=None):
    db = pathlib.Path(db_path) if db_path is not None else _msgdb()
    db_key = str(db)
    with _cache_lock:
        now = time.time()
        entry = _cache["id2user"].get(db_key)
        if entry is not None and now - entry["ts"] < CACHE_TTL:
            return entry["map"]
        m = {}
        for rowid, uname in wx.q(db, "select rowid,user_name from Name2Id", _key()):
            uname = wx._as_str(uname)
            if uname:
                m[int(rowid)] = uname
        _cache["id2user"][db_key] = {"ts": now, "map": m}
        return m


_names = {"ts": 0.0, "v": {}}


def names():
    with _cache_lock:
        if time.time() - _names["ts"] > 120 or not _names["v"]:
            db = wx.dbdir(account()) / "contact/contact.db"
            snap = wx.snapshot([db])
            out = {}
            for u, remark, nick, alias in wx.q(snap / "contact.db",
                                               "select username, remark, nick_name, alias from contact", wx.my_key(account())):
                u, remark, nick, alias = wx._as_str(u), wx._as_str(remark), wx._as_str(nick), wx._as_str(alias)
                out[u] = (remark or nick or alias or u)
            _names.update(ts=time.time(), v=out)
        return _names["v"]


def me():
    return account().rsplit("_", 1)[0]


_contacts = {"ts": 0.0, "v": []}


def contacts(limit: int = 20000, refresh: bool = False):
    """联系人 / 群 / 公众号。

    4.2 的 contact 表列很多且随版本变，所以列名从 sqlite_master 的建表语句里取，
    只挑我们认识的，缺列不报错。结果缓存 120s。
    """
    with _cache_lock:
        if not refresh and time.time() - _contacts["ts"] < 120 and _contacts["v"]:
            return _contacts["v"]
        acct = account()
        db = wx.dbdir(acct) / "contact/contact.db"
        snap = wx.snapshot([db])
        path = snap / "contact.db"
        key = wx.my_key(acct)
        ddl = wx.q(path, "select sql from sqlite_master where name='contact'", key)
        cols = []
        if ddl and ddl[0][0]:
            cols = re.findall(r"(?:\(|,)\s*([a-z_][a-z0-9_]*)\s+(?:INTEGER|TEXT|BLOB|REAL|NUMERIC)",
                              ddl[0][0], re.I)
        want = [c for c in ("username", "remark", "nick_name", "alias", "local_type") if c in cols]
        if "username" not in want:
            want = ["username"]
        rows = wx.q(path, f"select {','.join(want)} from contact "
                          f"where username is not null and username != '' limit {int(limit)}", key)
        out = []
        for row in rows:
            d = dict(zip(want, row))
            u = wx._as_str(d.get("username"))
            if not u:
                continue
            remark = wx._as_str(d.get("remark"))
            nick = wx._as_str(d.get("nick_name"))
            alias = wx._as_str(d.get("alias"))
            name = remark or nick or alias or u
            if u.endswith("@chatroom"):
                kind = "group"
            elif u.startswith("gh_"):
                kind = "official"
            elif u == "filehelper":
                kind = "filehelper"
            else:
                kind = "person"
            out.append({"username": u, "name": name,
                        "remark": remark, "nick": nick,
                        "alias": alias, "kind": kind,
                        "local_type": int(d.get("local_type") or 0)})
        out.sort(key=lambda c: (c["kind"] != "person", c["name"]))
        _contacts.update(ts=time.time(), v=out)
        return out


def session_rows():
    """SessionTable 的轻量读法：只给流式推送用，不带名字和表名解析。"""
    acct = account()
    db = wx.dbdir(acct) / "session/session.db"
    snap = wx.snapshot([db, pathlib.Path(str(db) + "-wal"), pathlib.Path(str(db) + "-shm")])
    rows = wx.q(snap / "session.db",
                "select username,last_timestamp,unread_count,summary from SessionTable",
                wx.my_key(acct))
    out = []
    for u, ts, un, summary in rows:
        u = wx._as_str(u)
        if not u:
            continue
        out.append({"username": u, "last_ts": int(ts or 0), "unread": int(un or 0),
                    "summary": wx._as_str(summary)})
    return out


def label(lt):
    base = int(lt or 0) & 0xFFFFFFFF
    return TYPE_TAG.get(base, f"type{base}")


def clean(body):
    if not body:
        return ""
    if body.lstrip().startswith("<"):
        for tag in ("title", "des"):
            m = re.search(rf"<{tag}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{tag}>", body, re.S)
            if m:
                return _html.unescape(m.group(1).strip())[:120]
        return ""
    return body.strip()


def chat_list():
    db = wx.dbdir(account()) / "session/session.db"
    snap = wx.snapshot([db, pathlib.Path(str(db) + "-wal"), pathlib.Path(str(db) + "-shm")])
    rows = wx.q(snap / "session.db",
                "select username,last_timestamp,unread_count,summary from SessionTable", wx.my_key(account()))
    nm = names()
    out = []
    for u, ts, un, summary in rows:
        u = wx._as_str(u)
        summary = wx._as_str(summary)
        if not u or u.startswith("gh_") or u == "brandsessionholder":
            continue
        t = table_of(u)
        if not t:
            continue
        out.append({
            "username": u,
            "name": nm.get(u) or summary or u,
            "kind": "group" if u.endswith("@chatroom") else ("filehelper" if u == "filehelper" else "person"),
            "last_ts": int(ts or 0),
            "unread": int(un or 0),
            "summary": summary,
            "table": t,
        })
    out.sort(key=lambda c: -c["last_ts"])
    return out


def resolve(s: str) -> str:
    """把「备注名 / 群名 / 微信号 / wxid」都归一到 username。

    发送侧用名字（Qt 界面按显示名匹配），读消息侧必须用 username
    （消息表是 Msg_<md5(username)>）。这里只做读侧的归一。
    """
    s = (s or "").strip()
    if not s:
        return ""
    if table_of(s):
        return s
    for u, n in names().items():
        if n and n == s:
            return u
    try:
        for c in contacts():
            if s in (c.get("name"), c.get("alias"), c.get("remark"), c.get("nick")):
                if table_of(c["username"]):
                    return c["username"]
    except (Exception, SystemExit):         # noqa: BLE001  联系人读不了就按原名试
        pass
    return s


def messages(username, limit=60, before_ts=None, after_ts=None, before_id=None):
    username = resolve(username)
    t = table_of(username)
    if not t:
        return []
    shards = _shards_of(t)
    if not shards:
        return []
    key = _key()
    where = []
    if before_id:
        where.append(f"local_id < {int(before_id)}")
    if before_ts:
        where.append(f"create_time < {int(before_ts)}")
    if after_ts:
        where.append(f"create_time > {int(after_ts)}")
    w = ("where " + " and ".join(where)) if where else ""
    nm = names()
    my = me()
    sql = (
        f"select local_id,local_type,create_time,real_sender_id,message_content,"
        f"WCDB_CT_message_content from {t} {w} order by local_id desc limit {int(limit)}"
    )
    out = []
    for db in shards:
        rows = wx.q(db, sql, key)
        i2u = _id2user(db)
        for lid, lt, ts, sid, content, ctype in rows:
            body = wx.text_of(content, ctype) if content not in (None, "") else ""
            snd, body = wx.split_sender(body)
            snd = snd or i2u.get(int(sid or 0), "")
            mine = (snd == my)
            out.append({
                "id": int(lid), "ts": int(ts or 0), "type": label(lt),
                "from": "me" if mine else (nm.get(snd) or snd or "对方"),
                "sender": snd, "mine": mine,
                "text": clean(body),
                "raw_len": len(body or ""),
            })
    if len(shards) > 1:
        out.sort(key=lambda m: (m["ts"], m["id"]), reverse=True)
        out = out[:int(limit)]
    out.reverse()
    return out


def latest_ts(username):
    rows = messages(username, limit=1)
    return rows[-1]["ts"] if rows else 0


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _fresh_export_db() -> pathlib.Path | None:
    exp = _cfg.export_db()
    if not exp or not exp.is_file():
        return None
    try:
        exp_mtime = exp.stat().st_mtime
    except OSError:
        return None
    try:
        msg_dir = wx.dbdir(account()) / "message"
        src_shards = _list_message_shards(msg_dir)
        src_files = []
        for s in src_shards:
            src_files.append(s)
            wal = pathlib.Path(str(s) + "-wal")
            if wal.exists():
                src_files.append(wal)
        if src_files:
            latest_src = max(p.stat().st_mtime for p in src_files)
            if exp_mtime < latest_src:
                return None
    except (Exception, SystemExit):
        pass
    return exp


def _search_export_db(exp: pathlib.Path, qtext: str, only_chat, cut: int, limit: int):
    pat = "%" + _escape_like(qtext) + "%"
    conn = sqlite3.connect(f"file:{exp}?mode=ro", uri=True)
    try:
        sql = (
            "SELECT m.chat, COALESCE(c.name, m.chat), m.local_id, m.ts, m.sender, m.text "
            "FROM messages m LEFT JOIN chats c ON c.username = m.chat "
            "WHERE m.ts >= ? AND m.text LIKE ? ESCAPE '\\'"
        )
        params = [cut, pat]
        if only_chat:
            sql += " AND m.chat = ?"
            params.append(only_chat)
        sql += " ORDER BY m.ts DESC LIMIT ?"
        params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [
        {
            "chat": r[0] or "",
            "chat_name": r[1] or r[0] or "",
            "id": int(r[2] or 0),
            "ts": int(r[3] or 0),
            "wxid": r[4] or "",
            "text": (r[5] or "")[:200],
        }
        for r in rows
    ]


def search(qtext, only_chat=None, days=30, limit=50):
    """在汇总库（新鲜时）或各会话分表/分片里搜索；转义 LIKE 通配符并支持 zstd 压缩消息。"""
    from concurrent.futures import ThreadPoolExecutor

    cut = int(time.time() - float(days) * 86400)
    exp = _fresh_export_db()
    if exp is not None:
        try:
            return _search_export_db(exp, qtext, only_chat, cut, limit)
        except Exception:
            pass

    key = _key()
    chats = chat_list()
    if only_chat:
        chats = [c for c in chats if c["username"] == only_chat]
    pat = "%" + _escape_like(qtext) + "%"
    lit = "'" + pat.replace("'", "''") + "'"
    needle = qtext.lower()
    tasks = [(c, db) for c in chats for db in _shards_of(c["table"])]
    if not tasks:
        return []
    hits = []

    def one(task):
        c, db = task
        i2u = _id2user(db)
        out = []
        # 1) 未压缩文本：SQLite LIKE + ESCAPE '\'
        try:
            rows = wx.q(
                db,
                f"select local_id,create_time,real_sender_id,message_content,"
                f"WCDB_CT_message_content from {c['table']} "
                f"where create_time >= {cut} "
                f"and (WCDB_CT_message_content is null or WCDB_CT_message_content in (0, '0')) "
                f"and message_content like {lit} escape '\\' "
                f"order by create_time desc limit 30",
                key,
            )
        except Exception:
            rows = []
        for lid, ts, sid, content, ctype in rows:
            body = wx.text_of(content, ctype) if content not in (None, "") else ""
            _, body = wx.split_sender(body)
            body = clean(body)
            if body:
                out.append({
                    "chat": c["username"], "chat_name": c["name"], "id": int(lid),
                    "ts": int(ts or 0), "wxid": i2u.get(int(sid or 0), ""), "text": body[:200],
                })
        # 2) zstd 压缩行：时间窗内拉取并解压匹配
        try:
            crows = wx.q(
                db,
                f"select local_id,create_time,real_sender_id,message_content,"
                f"WCDB_CT_message_content from {c['table']} "
                f"where create_time >= {cut} "
                f"and WCDB_CT_message_content is not null "
                f"and WCDB_CT_message_content not in (0, '0') "
                f"order by create_time desc limit {_ZSTD_SCAN_LIMIT}",
                key,
            )
        except Exception:
            crows = []
        matched_z = 0
        for lid, ts, sid, content, ctype in crows:
            if content in (None, ""):
                continue
            body = wx.text_of(content, ctype)
            _, body = wx.split_sender(body)
            body = clean(body)
            if body and needle in body.lower():
                out.append({
                    "chat": c["username"], "chat_name": c["name"], "id": int(lid),
                    "ts": int(ts or 0), "wxid": i2u.get(int(sid or 0), ""), "text": body[:200],
                })
                matched_z += 1
                if matched_z >= 30:
                    break
        return out

    with ThreadPoolExecutor(max_workers=10) as ex:
        for got in ex.map(one, tasks):
            hits.extend(got)
    hits.sort(key=lambda h: -h["ts"])
    return hits[:int(limit)]



CONTAINER_TMP = pathlib.Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/tmp"


def _inline_send(target, text, timeout=14):
    """走注入的 wxsend.dylib：写命令文件 + 等结果文件。不需要任何系统授权。"""
    cmd = CONTAINER_TMP / "wxsend.cmd"
    out = CONTAINER_TMP / "wxsend.out"
    with _inline_lock:
        try:
            if out.exists():
                out.unlink()
            cmd.write_text(f"{target}\t{text}", encoding="utf-8")
        except OSError as e:
            return f"err:{e}"
        end = time.time() + timeout
        while time.time() < end:
            try:
                if out.exists():
                    v = out.read_text(encoding="utf-8").strip()
                    if not v or v == "pending":
                        time.sleep(0.2)
                        continue
                    return v
            except OSError:
                pass
            time.sleep(0.15)
    return "err:timeout"


def _inline_ping():
    cmd = CONTAINER_TMP / "wxsend.cmd"
    out = CONTAINER_TMP / "wxsend.out"
    with _inline_lock:
        try:
            if out.exists():
                out.unlink()
            cmd.write_text("PING", encoding="utf-8")
        except OSError:
            return ""
        end = time.time() + 3
        while time.time() < end:
            try:
                if out.exists():
                    v = out.read_text(encoding="utf-8").strip()
                    if v:
                        return v
            except OSError:
                pass
            time.sleep(0.1)
    return ""

def _wx_run(args, timeout=60, mode="send"):
    """跑 wxagent：先用二进制直跑（父进程被授权时最快）；不行再用 LaunchServices 起 app。

    通过 open 启动时 TCC 认得是 WxAgent.app 自己，所以用户在「辅助功能」里给这个 app
    授权就能用，不必给 Terminal/Python/node 授权。
    """
    out_file = pathlib.Path(tempfile.gettempdir()) / f"wxagent_{os.getpid()}_{int(time.time()*1000)}.json"
    attempts = [(0, [str(WXAGENT)] + args + ["--out", str(out_file)]),
                (1, ["open", "-n", "-a", str(WXAPP), "--args"] + args + ["--out", str(out_file)])]
    last = {"code": -1, "msg": "wxagent 没有输出"}
    for kind, cmd in attempts:
        try:
            if out_file.exists():
                out_file.unlink()
            if kind == 0:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
                text = (p.stdout or "") + (p.stderr or "")
            else:
                subprocess.run(cmd, capture_output=True, text=True, timeout=20)
                text = ""
            deadline = time.time() + timeout
            while time.time() < deadline:
                if out_file.exists() and out_file.stat().st_size:
                    break
                time.sleep(0.2)
            if out_file.exists():
                d = json.loads(out_file.read_text())
                last = {"code": int(d.get("code", -1)), "msg": d.get("msg", "")}
            elif text.strip():
                last = {"code": p.returncode, "msg": text.strip()}
        except Exception as e:
            last = {"code": -1, "msg": str(e)}
        if mode == "check":
            if "ax_trusted=1" in last["msg"]:
                break
        else:
            if last["code"] != 3:      # 3 = 未授权，换下一条路再试
                break
    try:
        if out_file.exists():
            out_file.unlink()
    except Exception:
        pass
    return last


def ax_status():
    """只有注入通道。绝不拉起 WxAgent —— 那会让 macOS 把授权请求算到 python/node 头上，
    页面轮询 /api/status 时就会反复弹窗。"""
    ping = _inline_ping()
    if ping.startswith("pong"):
        m = dict(re.findall(r"(\w+)=(\d+)", ping))
        return {"trusted": True, "inline": True, "wechat_pid": 0,
                "windows": int(m.get("windows", 0)), "msg": ping}
    return {"trusted": False, "inline": False, "wechat_pid": 0, "windows": 0,
            "msg": ping or "注入通道没有响应"}


def _verify_receipt(display, text, timeout=6.0):
    """发完在 DB 里找这条消息：True 已落库 / False 超时没看到 / None 查不了（无密钥等）。

    只看「我」发的最后几条；用前 40 字比对，避免被 xmlish 正文影响。
    """
    try:
        nm = names()
        uname = next((u for u, n in nm.items() if n == display), display)
        head = text.strip()[:40]
        if not head:
            return None
        end = time.time() + timeout
        while time.time() < end:
            for m in messages(uname, limit=5):
                if m.get("mine") and head in (m.get("text") or ""):
                    return True
            time.sleep(0.6)
        return False
    except (Exception, SystemExit):
        return None


def _looks_like_wxid(s: str) -> bool:
    if not s:
        return False
    return (s == "filehelper" or s.endswith("@chatroom")
            or s.startswith(("wxid_", "gh_")))


def send(username, text, dry=False, via="core"):
    """发消息：默认 via=core 走无 UI 底层 SendText 直发；
    UI 方案（via=slot / key / auto 或旧文件队列）保留在仓库内按需显式指定。
    """
    if dry:                                   # dry 不该碰数据库：未配置也要能自检
        return {"ok": True, "target": username, "code": 0, "out": "[dry]", "err": "", "via": "dry"}
    try:
        nm = names()
    except (Exception, SystemExit):
        nm = {}
    resolved = username if _looks_like_wxid(username) else resolve(username)
    wxid = resolved if _looks_like_wxid(resolved) else (resolved if resolved != username else "")
    target = nm.get(resolved) or nm.get(username) or username
    agent_err = ""
    try:
        from . import agent as A
        if A.available():
            d = A.send(target, text, switch_chat=(via != "core" and bool(username)),
                       via=via, wxid=wxid or None)
            receipt = _verify_receipt(target, text)
            return {"ok": True, "target": target, "code": 0, "out": d, "err": "",
                    "via": d.get("via") or via or "core", "receipt": receipt}
    except Exception as e:
        agent_err = str(e)
        if via == "core":
            return {"ok": False, "target": target, "code": getattr(e, "code", 5),
                    "out": "", "err": agent_err, "via": "core"}
    inline = _inline_send(target, text)
    ok = inline.startswith("ok")
    out = {"ok": ok, "target": target, "code": 0 if ok else 5,
           "out": inline if ok else "", "err": "" if ok else inline, "via": "inline"}
    if agent_err:
        out["agent_err"] = agent_err
    return out
