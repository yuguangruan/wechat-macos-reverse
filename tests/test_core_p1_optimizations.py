"""P1 core 与 wx 优化回归测试（全离线，不依赖真实微信或密钥）。"""
from __future__ import annotations

import ctypes
import hashlib
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wxr import config, core, wx  # noqa: E402


def _zstd_compress(data: bytes) -> bytes | None:
    try:
        lib = ctypes.CDLL("/opt/homebrew/lib/libzstd.1.dylib")
    except OSError:
        return None
    lib.ZSTD_compressBound.restype = ctypes.c_size_t
    lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
    lib.ZSTD_compress.restype = ctypes.c_size_t
    lib.ZSTD_compress.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
    ]
    lib.ZSTD_isError.restype = ctypes.c_uint
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
    bound = lib.ZSTD_compressBound(len(data))
    dst = ctypes.create_string_buffer(bound)
    n = lib.ZSTD_compress(dst, bound, data, len(data), 1)
    if lib.ZSTD_isError(n):
        return None
    return dst.raw[:n]


def _make_fake_wxq(sqlite_conn_map=None):
    """返回一个替代 wx.q 的函数：直接查询明文 SQLite 文件，返回与 wx.q 一致的类型。"""

    def fake_q(db, sql, key):
        p = pathlib.Path(db)
        conn = sqlite3.connect(str(p))
        try:
            rows = conn.execute(sql).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            cells = []
            for v in r:
                if v is None:
                    cells.append(None)
                elif isinstance(v, bytes):
                    cells.append(v)
                else:
                    cells.append(str(v))
            out.append(cells)
        return out

    return fake_q


def _table_name(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode()).hexdigest()


def _create_msg_shard(path: pathlib.Path, id2user: dict[int, str], tables: dict[str, list[tuple]]):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    for rowid, uname in sorted(id2user.items()):
        conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)", (rowid, uname))
    for tname, rows in tables.items():
        conn.execute(
            f"CREATE TABLE {tname} ("
            "local_id INTEGER, local_type INTEGER, create_time INTEGER, "
            "real_sender_id INTEGER, message_content BLOB, WCDB_CT_message_content INTEGER)"
        )
        conn.executemany(
            f"INSERT INTO {tname} VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
    conn.commit()
    conn.close()


class MultiShardAndCacheTTLCase(unittest.TestCase):
    def setUp(self):
        core._clear_cache()

    def tearDown(self):
        core._clear_cache()

    def _setup_account_tree(self, root: pathlib.Path, account: str):
        base = root / "xwechat_files"
        msg_dir = base / account / "db_storage" / "message"
        msg_dir.mkdir(parents=True, exist_ok=True)
        sess_db = base / account / "db_storage" / "session" / "session.db"
        sess_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(sess_db))
        conn.execute("CREATE TABLE SessionTable (username TEXT, last_timestamp INTEGER, unread_count INTEGER, summary TEXT)")
        conn.commit()
        conn.close()
        c_db = base / account / "db_storage" / "contact" / "contact.db"
        c_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(c_db))
        conn.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
        conn.execute("INSERT INTO contact VALUES ('wxid_alice', 'Alice', 'AliceN', '')")
        conn.execute("INSERT INTO contact VALUES ('wxid_bob', 'Bob', 'BobN', '')")
        conn.execute("INSERT INTO contact VALUES ('wxid_me', 'Me', 'MeN', '')")
        conn.commit()
        conn.close()
        return base, msg_dir, sess_db

    def test_multi_shard_sorting_table_map_messages_search_and_id2user(self):
        now = int(time.time())
        acct = "wxid_me_1234"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            base, msg_dir, sess_db = self._setup_account_tree(root, acct)
            t_alice = _table_name("wxid_alice")
            t_bob = _table_name("wxid_bob")

            # shard 0: alice + id=1 -> wxid_alice; shard 1: bob + id=1 -> wxid_bob (same rowid, different Name2Id!)
            _create_msg_shard(
                msg_dir / "message_0.db",
                {1: "wxid_alice", 2: "wxid_me"},
                {t_alice: [(1, 1, now - 100, 1, "hello 100% from alice", 0)]},
            )
            _create_msg_shard(
                msg_dir / "message_1.db",
                {1: "wxid_bob", 2: "wxid_me"},
                {t_bob: [(1, 1, now - 50, 1, "hello bob_shard_1", 0)]},
            )
            # Non-numeric auxiliary DB should be ignored by shard scan
            aux = msg_dir / "message_fts.db"
            sqlite3.connect(str(aux)).close()

            # Register both sessions
            conn = sqlite3.connect(str(sess_db))
            conn.execute("INSERT INTO SessionTable VALUES ('wxid_alice', ?, 0, 'a')", (now - 100,))
            conn.execute("INSERT INTO SessionTable VALUES ('wxid_bob', ?, 0, 'b')", (now - 50,))
            conn.commit()
            conn.close()

            fake_exp = root / "nonexistent_export.db"
            with (
                mock.patch.object(wx, "BASE", base),
                mock.patch.object(core, "account", return_value=acct),
                mock.patch.object(wx, "my_key", return_value="ab" * 32),
                mock.patch.object(wx, "q", side_effect=_make_fake_wxq()),
                mock.patch.object(config, "export_db", return_value=fake_exp),
            ):
                shards = core._msgdbs()
                self.assertEqual([p.name for p in shards], ["message_0.db", "message_1.db"])
                self.assertEqual(core.table_of("wxid_alice"), t_alice)
                self.assertEqual(core.table_of("wxid_bob"), t_bob)

                m_alice = core.messages("wxid_alice", limit=10)
                self.assertEqual(len(m_alice), 1)
                self.assertEqual(m_alice[0]["sender"], "wxid_alice")

                m_bob = core.messages("wxid_bob", limit=10)
                self.assertEqual(len(m_bob), 1)
                self.assertEqual(m_bob[0]["sender"], "wxid_bob")

                # Per-shard Name2Id isolation: rowid 1 maps differently per shard
                self.assertEqual(core._id2user(shards[0])[1], "wxid_alice")
                self.assertEqual(core._id2user(shards[1])[1], "wxid_bob")

                hits = core.search("bob_shard_1", days=7)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["chat"], "wxid_bob")
                self.assertEqual(hits[0]["wxid"], "wxid_bob")

    def test_single_chat_spanning_multiple_shards_merges_messages(self):
        now = int(time.time())
        acct = "wxid_me_1234"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            base, msg_dir, _ = self._setup_account_tree(root, acct)
            t_alice = _table_name("wxid_alice")
            _create_msg_shard(
                msg_dir / "message_0.db",
                {1: "wxid_alice"},
                {t_alice: [(1, 1, now - 300, 1, "old msg", 0), (2, 1, now - 200, 1, "mid msg", 0)]},
            )
            _create_msg_shard(
                msg_dir / "message_1.db",
                {1: "wxid_alice"},
                {t_alice: [(1, 1, now - 50, 1, "new msg", 0)]},
            )
            with (
                mock.patch.object(wx, "BASE", base),
                mock.patch.object(core, "account", return_value=acct),
                mock.patch.object(wx, "my_key", return_value="ab" * 32),
                mock.patch.object(wx, "q", side_effect=_make_fake_wxq()),
            ):
                msgs = core.messages("wxid_alice", limit=2)
                self.assertEqual([m["text"] for m in msgs], ["mid msg", "new msg"])

    def test_numeric_shard_ordering_message_10_after_message_2(self):
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            for name in ("message_10.db", "message_2.db", "message_0.db", "message_fts.db", "message_0.db-wal"):
                (d / name).write_bytes(b"")
            got = [p.name for p in core._list_message_shards(d)]
            self.assertEqual(got, ["message_0.db", "message_2.db", "message_10.db"])

    def test_cache_ttl_refreshes_tables_and_per_shard_id2user(self):
        acct = "wxid_me_1234"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            base, msg_dir, _ = self._setup_account_tree(root, acct)
            t_alice = _table_name("wxid_alice")
            _create_msg_shard(
                msg_dir / "message_0.db",
                {1: "wxid_alice"},
                {t_alice: []},
            )
            fake_now = [1000.0]
            with (
                mock.patch.object(wx, "BASE", base),
                mock.patch.object(core, "account", return_value=acct),
                mock.patch.object(wx, "my_key", return_value="ab" * 32),
                mock.patch.object(wx, "q", side_effect=_make_fake_wxq()) as mq,
                mock.patch.object(core.time, "time", side_effect=lambda: fake_now[0]),
            ):
                self.assertEqual(core.table_of("wxid_alice"), t_alice)
                self.assertEqual(core._id2user()[1], "wxid_alice")
                calls_after_first = mq.call_count

                # Within 60s TTL -> served from cache
                fake_now[0] += 30.0
                self.assertEqual(core.table_of("wxid_alice"), t_alice)
                self.assertEqual(core._id2user()[1], "wxid_alice")
                self.assertEqual(mq.call_count, calls_after_first)

                # Mutate DB and advance past 60s TTL
                t_bob = _table_name("wxid_bob")
                conn = sqlite3.connect(str(msg_dir / "message_0.db"))
                conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (2, 'wxid_bob')")
                conn.execute(
                    f"CREATE TABLE {t_bob} (local_id INTEGER, local_type INTEGER, create_time INTEGER, "
                    "real_sender_id INTEGER, message_content BLOB, WCDB_CT_message_content INTEGER)"
                )
                conn.commit()
                conn.close()

                fake_now[0] += 31.0  # total elapsed 61s >= CACHE_TTL (60s)
                self.assertEqual(core.table_of("wxid_bob"), t_bob)
                self.assertEqual(core._id2user()[2], "wxid_bob")


class SearchUpgradeCase(unittest.TestCase):
    def setUp(self):
        core._clear_cache()

    def tearDown(self):
        core._clear_cache()

    def test_like_wildcards_escaped_and_zstd_rows_searchable(self):
        now = int(time.time())
        acct = "wxid_me_1234"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            base = root / "xwechat_files"
            msg_dir = base / acct / "db_storage" / "message"
            sess_db = base / acct / "db_storage" / "session" / "session.db"
            c_db = base / acct / "db_storage" / "contact" / "contact.db"
            sess_db.parent.mkdir(parents=True, exist_ok=True)
            c_db.parent.mkdir(parents=True, exist_ok=True)

            conn = sqlite3.connect(str(sess_db))
            conn.execute("CREATE TABLE SessionTable (username TEXT, last_timestamp INTEGER, unread_count INTEGER, summary TEXT)")
            conn.execute("INSERT INTO SessionTable VALUES ('wxid_alice', ?, 0, 'a')", (now,))
            conn.commit()
            conn.close()

            conn = sqlite3.connect(str(c_db))
            conn.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
            conn.execute("INSERT INTO contact VALUES ('wxid_alice', 'Alice', '', '')")
            conn.commit()
            conn.close()

            t_alice = _table_name("wxid_alice")
            rows = [
                (1, 1, now - 10, 1, "discount 100% off", 0),
                (2, 1, now - 9, 1, "discount 1000 off", 0),
                (3, 1, now - 8, 1, "file foo_bar.txt", 0),
                (4, 1, now - 7, 1, "file fooxbar.txt", 0),
                (5, 1, now - 6, 1, r"path C:\temp\demo", 0),
                (6, 1, now - 5, 1, "path C:tempdemo", 0),
            ]
            compressed = _zstd_compress("secret zstd_keyword_42 message".encode("utf-8"))
            if compressed is not None:
                rows.append((7, 1, now - 4, 1, compressed, 4))
            _create_msg_shard(msg_dir / "message_0.db", {1: "wxid_alice"}, {t_alice: rows})

            fake_exp = root / "missing_export.db"
            with (
                mock.patch.object(wx, "BASE", base),
                mock.patch.object(core, "account", return_value=acct),
                mock.patch.object(wx, "my_key", return_value="ab" * 32),
                mock.patch.object(wx, "q", side_effect=_make_fake_wxq()),
                mock.patch.object(config, "export_db", return_value=fake_exp),
            ):
                h_pct = core.search("100%", days=7)
                self.assertEqual([h["text"] for h in h_pct], ["discount 100% off"])

                h_under = core.search("foo_bar", days=7)
                self.assertEqual([h["text"] for h in h_under], ["file foo_bar.txt"])

                h_bs = core.search(r"C:\temp", days=7)
                self.assertEqual([h["text"] for h in h_bs], [r"path C:\temp\demo"])

                if compressed is not None:
                    h_z = core.search("ZSTD_KEYWORD_42", days=7)
                    self.assertEqual(len(h_z), 1)
                    self.assertIn("zstd_keyword_42", h_z[0]["text"])

    def test_search_prefers_fresh_export_db_and_skips_stale(self):
        now = int(time.time())
        acct = "wxid_me_1234"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            base = root / "xwechat_files"
            msg_dir = base / acct / "db_storage" / "message"
            sess_db = base / acct / "db_storage" / "session" / "session.db"
            c_db = base / acct / "db_storage" / "contact" / "contact.db"
            sess_db.parent.mkdir(parents=True, exist_ok=True)
            c_db.parent.mkdir(parents=True, exist_ok=True)

            conn = sqlite3.connect(str(sess_db))
            conn.execute("CREATE TABLE SessionTable (username TEXT, last_timestamp INTEGER, unread_count INTEGER, summary TEXT)")
            conn.execute("INSERT INTO SessionTable VALUES ('wxid_alice', ?, 0, 'a')", (now,))
            conn.commit()
            conn.close()

            conn = sqlite3.connect(str(c_db))
            conn.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
            conn.execute("INSERT INTO contact VALUES ('wxid_alice', 'Alice', '', '')")
            conn.commit()
            conn.close()

            t_alice = _table_name("wxid_alice")
            live_db = msg_dir / "message_0.db"
            _create_msg_shard(
                live_db,
                {1: "wxid_alice"},
                {t_alice: [(1, 1, now - 10, 1, "from_live_100%", 0)]},
            )

            exp_db = root / "wechat.db"
            econn = sqlite3.connect(str(exp_db))
            econn.execute("CREATE TABLE chats (username TEXT PRIMARY KEY, name TEXT)")
            econn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat TEXT, local_id INTEGER, ts INTEGER, sender TEXT, text TEXT)")
            econn.execute("INSERT INTO chats VALUES ('wxid_alice', 'AliceExport')")
            econn.execute("INSERT INTO messages VALUES (1, 'wxid_alice', 99, ?, 'wxid_alice', 'from_export_100%')", (now - 5,))
            econn.execute("INSERT INTO messages VALUES (2, 'wxid_alice', 100, ?, 'wxid_alice', 'from_export_1000')", (now - 4,))
            econn.commit()
            econn.close()

            # Make export DB newer than live DB -> prefer export DB
            os.utime(live_db, (now - 100, now - 100))
            os.utime(exp_db, (now, now))
            with (
                mock.patch.object(wx, "BASE", base),
                mock.patch.object(core, "account", return_value=acct),
                mock.patch.object(wx, "my_key", return_value="ab" * 32),
                mock.patch.object(wx, "q", side_effect=_make_fake_wxq()),
                mock.patch.object(config, "export_db", return_value=exp_db),
            ):
                hits = core.search("100%", days=7)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["chat_name"], "AliceExport")
                self.assertEqual(hits[0]["text"], "from_export_100%")

                # Make export DB stale -> fall back to live DB
                os.utime(exp_db, (now - 200, now - 200))
                hits_live = core.search("100%", days=7)
                self.assertEqual(len(hits_live), 1)
                self.assertEqual(hits_live[0]["text"], "from_live_100%")


class SnapshotSafetyAndDetectAccountCase(unittest.TestCase):
    def test_snapshot_thread_safe_removes_stale_wal_and_atexit_cleans_up(self):
        with tempfile.TemporaryDirectory() as td:
            src_dir = pathlib.Path(td) / "src"
            src_dir.mkdir()
            db = src_dir / "test.db"
            wal = src_dir / "test.db-wal"
            db.write_bytes(b"db-v1")
            wal.write_bytes(b"wal-v1")

            dest = pathlib.Path("/tmp") / f"wxsnap_{os.getpid()}"
            # Run initial snapshot with WAL
            wx.snapshot([db, wal], dest=dest)
            self.assertTrue((dest / "test.db").exists())
            self.assertTrue((dest / "test.db-wal").exists())

            # Remove source WAL and re-snapshot -> stale WAL in dest must be removed
            wal.unlink()
            wx.snapshot([db, wal], dest=dest)
            self.assertFalse((dest / "test.db-wal").exists())

            # Concurrent snapshots must not raise
            errors = []

            def worker(i):
                try:
                    for _ in range(10):
                        wx.snapshot([db], dest=dest)
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(errors, [])

            # Cleanup removes tracked temp dir
            wx.cleanup_snapshots()
            self.assertFalse(dest.exists())

    def test_detect_account_single_zero_multi_and_tcc(self):
        good_key = "aa" * 32
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            for acc in ("acc_one", "acc_two"):
                sess = base / acc / "db_storage" / "session" / "session.db"
                sess.parent.mkdir(parents=True)
                sess.write_bytes(b"stub")

            def fake_q(db, sql, key):
                # Only acc_one succeeds for good_key; both fail for bad_key
                p = str(db)
                if key == good_key and "session.db" in p:
                    # Identify account from snapshot source via call counter
                    return [["5"]]
                raise RuntimeError("wrong key")

            # Single match
            calls = [0]

            def single_q(db, sql, key):
                calls[0] += 1
                if calls[0] == 1 and key == good_key:
                    return [["3"]]
                raise RuntimeError("wrong key")

            with mock.patch.object(wx, "BASE", base), mock.patch.object(wx, "q", side_effect=single_q):
                self.assertEqual(wx.detect_account(good_key), "acc_one")

            # Zero matches -> LookupError without leaking key
            with mock.patch.object(wx, "BASE", base), mock.patch.object(wx, "q", side_effect=RuntimeError("bad")):
                with self.assertRaises(LookupError) as ctx:
                    wx.detect_account(good_key)
                self.assertNotIn(good_key, str(ctx.exception))

            # Multiple matches -> ValueError listing candidates without leaking key
            with mock.patch.object(wx, "BASE", base), mock.patch.object(wx, "q", return_value=[["1"]]):
                with self.assertRaises(ValueError) as ctx:
                    wx.detect_account(good_key)
                self.assertIn("acc_one", str(ctx.exception))
                self.assertIn("acc_two", str(ctx.exception))
                self.assertNotIn(good_key, str(ctx.exception))

            # TCC PermissionError cleanly raised and never leaks key
            with mock.patch.object(wx, "BASE", base), mock.patch.object(pathlib.Path, "iterdir", side_effect=PermissionError("tcc")):
                with self.assertRaises(PermissionError) as ctx:
                    wx.detect_account(good_key)
                self.assertNotIn(good_key, str(ctx.exception))


class AuditorFixesCase(unittest.TestCase):
    def test_notify_applescript_escapes_backslash_and_quotes(self):
        from wxr import notify
        s = notify._applescript_str('hi\\"there\nend\\')
        self.assertNotIn("\n", s)
        self.assertEqual(s, r'hi\\\"there end\\')

    def test_notify_wecom_rejects_non_http_scheme(self):
        from wxr import notify
        with self.assertRaises(ValueError):
            notify._wecom("file:///etc/passwd", "t", "b")

    def test_llm_anthropic_no_unbound_fin(self):
        from wxr import llm
        fake_conf = {
            "api": "anthropic",
            "base_url": "https://example.invalid",
            "api_key": "k",
            "model": "claude-test",
            "provider": "test",
        }
        responses = [
            {"content": [{"type": "text", "text": "part1"}], "stop_reason": "max_tokens"},
            {"content": [{"type": "text", "text": "complete"}], "stop_reason": "end_turn"},
        ]
        with mock.patch.object(llm, "_conf", return_value=fake_conf), \
             mock.patch.object(llm, "_post", side_effect=responses) as mp:
            out = llm.chat("hi", max_tokens=100, retries=1)
        self.assertEqual(out, "complete")
        self.assertEqual(mp.call_count, 2)

    def test_llm_post_rejects_non_http_scheme(self):
        from wxr import llm
        with self.assertRaises(ValueError):
            llm._post("file:///etc/passwd", {}, {})

    def test_zstd_rejects_oversized_frame_header(self):
        from wxr import zstd
        fake_frame = b"\x28\xb5\x2f\xfd\x00\x00\x00\x00"
        with mock.patch.object(zstd._lib, "ZSTD_getFrameContentSize", return_value=zstd.MAX_DECOMPRESSED_BYTES + 1):
            self.assertEqual(zstd.decompress(fake_frame), b"")

    def test_config_save_creates_0600(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "cfg.json"
            with mock.patch.object(config, "config_path", return_value=p):
                config.save({"account": "wxid_test", "key": "aa" * 32})
            mode = p.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_web_server_agent_allowlist_config_redaction_status_and_int_validation(self):
        import json
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from wxr import agent as A
        from wxr.web import server as web_server

        old_token, old_cors = web_server.TOKEN, web_server.CORS_ORIGIN
        web_server.TOKEN, web_server.CORS_ORIGIN = "", ""
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web_server.H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(path, method="GET", body=None, headers=None):
                data = json.dumps(body).encode() if body is not None else None
                hdrs = dict(headers or {})
                if data is not None:
                    hdrs.setdefault("Content-Type", "application/json")
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=hdrs)
                try:
                    with urllib.request.urlopen(r, timeout=3) as resp:
                        return resp.status, json.loads(resp.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode())

            # GET /api/agent?op=send -> 403
            c, j = req("/api/agent?op=send")
            self.assertEqual(c, 403)
            self.assertFalse(j["ok"])

            # GET /api/agent?op=status -> 200
            with mock.patch.object(A, "call", return_value={"alive": True}):
                c, j = req("/api/agent?op=status")
            self.assertEqual(c, 200)
            self.assertTrue(j["ok"])

            # GET /api/status when unconfigured -> 200 with configured=False
            with mock.patch.object(web_server.core, "account", side_effect=config.ConfigError("missing")), \
                 mock.patch.object(web_server.core, "ax_status", return_value={"trusted": False, "wechat_pid": 0}), \
                 mock.patch.object(web_server.llm, "status", return_value={"ok": False}):
                c, j = req("/api/status")
            self.assertEqual(c, 200)
            self.assertFalse(j["configured"])

            # GET /api/messages with non-int limit -> 400
            c, _ = req("/api/messages?chat=filehelper&limit=abc")
            self.assertEqual(c, 400)

            # POST /api/config rejects disallowed keys and redacts secrets
            c, _ = req("/api/config", method="POST", body={"key": "ff" * 32})
            self.assertEqual(c, 400)

            with tempfile.TemporaryDirectory() as td:
                cfg_p = pathlib.Path(td) / "config.json"
                with mock.patch.object(config, "config_path", return_value=cfg_p), \
                     mock.patch.dict(config._CACHE, {"cfg": None, "path": None}):
                    config.save({"account": "wxid_test", "key": "aa" * 32})
                    c, j = req("/api/config", method="POST", body={"channels": {"macos": False, "wecom_webhook": "https://example.invalid/hook"}})
                self.assertEqual(c, 200)
                self.assertEqual(j["config"]["key"], "***")
                self.assertEqual(j["config"]["channels"]["wecom_webhook"], "***")
                self.assertEqual(cfg_p.stat().st_mode & 0o777, 0o600)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)
            web_server.TOKEN, web_server.CORS_ORIGIN = old_token, old_cors

    def test_chatquery_invalid_mmdd_and_empty_sender_ids(self):
        from wxr import chatquery
        with self.assertRaises(SystemExit):
            chatquery.parse_date("02-31")
        self.assertEqual(chatquery.fetch_by({"table": "Msg_x"}, []), [])

    def test_pipeline_serve_static_allowlist(self):
        import ast
        src = (ROOT / "src" / "wxr" / "pipeline" / "serve.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_is_allowed_static")
        ns = {"pathlib": pathlib}
        exec(compile(ast.Module([fn_node], []), "serve.py", "exec"), ns)
        allowed = ns["_is_allowed_static"]
        self.assertTrue(allowed("/index.html"))
        self.assertTrue(allowed("/moments.html"))
        self.assertTrue(allowed("/chats/alice-123.html"))
        self.assertFalse(allowed("/wechat.db"))
        self.assertFalse(allowed("/chats.json"))
        self.assertFalse(allowed("/chats/../wechat.db"))


if __name__ == "__main__":
    unittest.main()
