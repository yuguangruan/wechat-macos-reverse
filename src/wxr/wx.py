"""读取加密中的微信库（快照副本，不碰运行中的文件句柄）。"""
import atexit, json, os, pathlib, shutil, subprocess, sys, tempfile, threading

from . import config as _cfg
from .zstd import decompress as _decompress

ROOT = _cfg.ROOT
WXQ = _cfg.wxq_path()
BASE = _cfg.WECHAT_FILES
DEFAULT_ACCOUNT = ""          # 留给调用方显式传入；CLI 会从 config 解析

_snap_lock = threading.RLock()
_temp_snap_dirs: set[pathlib.Path] = set()


def _should_track_temp_dir(dest: pathlib.Path) -> bool:
    pid = os.getpid()
    if dest.name not in (f"wxsnap_{pid}", f"wxassist_{pid}"):
        return False
    allowed_parents = {
        pathlib.Path("/tmp").resolve(),
        pathlib.Path("/private/tmp").resolve(),
        pathlib.Path(tempfile.gettempdir()).resolve(),
    }
    try:
        parent = dest.parent.resolve()
    except OSError:
        return False
    return parent in allowed_parents


def register_temp_dir(dest) -> None:
    p = pathlib.Path(dest)
    with _snap_lock:
        if _should_track_temp_dir(p):
            _temp_snap_dirs.add(p)


def cleanup_snapshots() -> None:
    """清理本进程创建的临时快照目录（/tmp/wxsnap_<pid>、/tmp/wxassist_<pid>）。"""
    with _snap_lock:
        dirs = list(_temp_snap_dirs)
        _temp_snap_dirs.clear()
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


atexit.register(cleanup_snapshots)


def _acc(account=None):
    return account or _cfg.account()


def account_dir(account=None):
    return BASE/_acc(account)


def dbdir(account=None):
    return account_dir(account)/"db_storage"


def my_key(account=None):
    return _cfg.key(account)


def snapshot(paths, dest=None):
    """APFS clone（毫秒级、CoW），拿不到就普通拷贝。线程安全，返回快照目录。"""
    dest = pathlib.Path(dest or (pathlib.Path("/tmp")/f"wxsnap_{os.getpid()}"))
    with _snap_lock:
        dest.mkdir(parents=True, exist_ok=True)
        if _should_track_temp_dir(dest):
            _temp_snap_dirs.add(dest)
        tid = threading.get_ident()
        for p in paths:
            p = pathlib.Path(p)
            tgt = dest/p.name
            if not p.exists():
                if p.name.endswith(("-wal", "-shm")) and tgt.exists():
                    try:
                        tgt.unlink()
                    except OSError:
                        pass
                continue
            tmp_tgt = dest/f".{p.name}.{tid}.tmp"
            try:
                if tmp_tgt.exists():
                    tmp_tgt.unlink()
                try:
                    subprocess.run(["cp", "-c", str(p), str(tmp_tgt)], check=True, capture_output=True)
                except (subprocess.CalledProcessError, FileNotFoundError):
                    shutil.copy2(p, tmp_tgt)
                os.replace(tmp_tgt, tgt)
            finally:
                if tmp_tgt.exists():
                    try:
                        tmp_tgt.unlink()
                    except OSError:
                        pass
    return dest


def detect_accounts(key: str) -> list[str]:
    """扫描 BASE/*/db_storage/session/session.db，返回能被该密钥解密的账号目录列表。

    不打印、不在异常中携带密钥；TCC PermissionError 会明确抛出。
    """
    k = (key or "").strip()
    if not k:
        raise ValueError("密钥为空")
    try:
        entries = sorted(BASE.iterdir())
    except PermissionError as e:
        raise PermissionError(f"无法访问微信数据目录（请检查 macOS「完全磁盘访问权限」）：{BASE}") from e
    except FileNotFoundError:
        return []

    matches: list[str] = []
    perm_err: PermissionError | None = None
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
            sess_db = entry / "db_storage" / "session" / "session.db"
            if not sess_db.exists():
                continue
            with tempfile.TemporaryDirectory(prefix="wxdetect_") as td:
                snap = snapshot(
                    [sess_db, pathlib.Path(str(sess_db) + "-wal"), pathlib.Path(str(sess_db) + "-shm")],
                    dest=td,
                )
                rows = q(snap / "session.db", "select count(*) from sqlite_master", k)
                if rows:
                    matches.append(entry.name)
        except PermissionError as e:
            perm_err = e
            continue
        except RuntimeError:
            # 密钥不匹配或库不可读，跳过（绝不泄漏密钥）
            continue
        except OSError:
            continue

    if not matches and perm_err is not None:
        raise PermissionError(f"无法读取微信数据库（请检查 macOS「完全磁盘访问权限」）：{BASE}") from perm_err
    return matches


def detect_account(key: str) -> str:
    """自动匹配单个本地微信账号目录；0 个抛 LookupError，多个抛 ValueError。"""
    matches = detect_accounts(key)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise LookupError("未能用该密钥匹配到任何本地账号目录")
    raise ValueError(f"密钥匹配到多个账号目录（{', '.join(matches)}），请显式传入 --account")


def unesc(s):
    if s == r"\N":
        return None
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i+1 < len(s):
            n = s[i+1]
            out.append({"t": "\t", "n": "\n", "r": "\r", "\\": "\\"}.get(n, n))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _maybe_blob(c):
    if not isinstance(c, str) or not c.startswith("0x") or len(c) % 2 != 0:
        return c
    h = c[2:]
    if all(ch in "0123456789abcdef" for ch in h):
        return bytes.fromhex(h)
    return c


def _as_str(v):
    if isinstance(v, bytes):
        return "0x" + v.hex()
    return v or ""


def q(db, sql, key):
    r = subprocess.run([str(WXQ), str(db), "@stdin", sql], input=f"{key}\n",
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"wxq rc={r.returncode}: {r.stderr.strip()[:300]}")
    rows = []
    for line in r.stdout.splitlines():
        cells = [unesc(x) for x in line.split("\t")]
        cells = [_maybe_blob(c) for c in cells]
        rows.append(cells)
    return rows


def text_of(content, ctype):
    """message_content 可能是 zstd 压缩的 bytes 或 str。"""
    if content is None:
        return ""
    b = content if isinstance(content, bytes) else content.encode("utf8", "surrogatepass")
    if ctype and ctype != "0":
        b = _decompress(b)
    return b.decode("utf8", "replace")


def split_sender(text):
    if text.startswith("<") or ":\n" not in text[:80]:
        return "", text
    head, body = text.split(":\n", 1)
    return head, body


def names(account=None):
    """username -> 展示名"""
    db = dbdir(account)/"contact/contact.db"
    snap = snapshot([db])
    rows = q(snap/"contact.db", "select username, remark, nick_name, alias from contact", my_key(account))
    out = {}
    for u, remark, nick, alias in rows:
        u, remark, nick, alias = _as_str(u), _as_str(remark), _as_str(nick), _as_str(alias)
        out[u] = (remark or nick or alias or u)
    return out


def me(account=None):
    return _acc(account).rsplit("_", 1)[0]


def chats(account=None):
    db = dbdir(account)/"session/session.db"
    snap = snapshot([db, str(db)+"-wal", str(db)+"-shm"])
    rows = q(snap/"session.db",
             "select username, last_timestamp, unread_count, summary from SessionTable", my_key(account))
    out = {}
    for u, ts, un, s in rows:
        u = _as_str(u)
        if not u:
            continue
        out[u] = dict(last=int(ts or 0), unread=int(un or 0), summary=_as_str(s))
    return out
