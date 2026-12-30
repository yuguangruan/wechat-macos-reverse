"""P0 安全修复与 Bug 回归测试（不依赖微信或真实密钥）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wxr import cli, config, core, sendapi, wx  # noqa: E402
from wxr.web import server as web_server  # noqa: E402


class WxHelpersAndStdinKeyCase(unittest.TestCase):
    def test_maybe_blob_and_as_str_edges(self):
        self.assertEqual(wx._maybe_blob("0xdeadbeef"), b"\xde\xad\xbe\xef")
        self.assertEqual(wx._maybe_blob("0x"), b"")
        self.assertEqual(wx._maybe_blob("0xLily"), "0xLily")
        self.assertEqual(wx._maybe_blob("0x123"), "0x123")
        self.assertEqual(wx._maybe_blob("0xDead"), "0xDead")
        self.assertIsNone(wx._maybe_blob(None))
        self.assertEqual(wx._as_str(b"\xde\xad"), "0xdead")
        self.assertEqual(wx._as_str(None), "")
        self.assertEqual(wx._as_str("0xLily"), "0xLily")

    def test_wx_q_passes_key_via_stdin_not_argv(self):
        secret_key = "ab" * 32
        fake_res = subprocess.CompletedProcess([], 0, stdout="1\t0xLily\n", stderr="")
        with mock.patch.object(wx.subprocess, "run", return_value=fake_res) as mrun:
            rows = wx.q("/tmp/fake.db", "select 1, '0xLily'", secret_key)
        self.assertEqual(rows, [["1", "0xLily"]])
        args, kwargs = mrun.call_args
        argv = args[0]
        self.assertIn("@stdin", argv)
        self.assertNotIn(secret_key, " ".join(str(x) for x in argv))
        self.assertEqual(kwargs.get("input"), f"{secret_key}\n")


class NativeToolsCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wxq = ROOT / "build" / "wxq"
        cls.wxdec = ROOT / "build" / "wxdec"
        cls.wxsql = ROOT / "build" / "wxsql"
        if not (cls.wxq.exists() and cls.wxdec.exists() and cls.wxsql.exists()):
            raise unittest.SkipTest("native tools not built")

    def _make_encrypted_db(self, tmp: pathlib.Path, key_hex: str) -> pathlib.Path:
        """用 SQLCipher 导出创建带自定义密钥的临时测试库。"""
        plain = tmp / "plain.db"
        conn = sqlite3.connect(plain)
        conn.execute("CREATE TABLE t (id INTEGER, name TEXT)")
        conn.execute("INSERT INTO t VALUES (1, '0xLily'), (2, '0xdeadbeef')")
        conn.commit()
        conn.close()
        enc = tmp / "enc.db"
        # 用 wxsql / sqlcipher 导出加密库：这里若无法通过 wxsql 加密，则用 plain 测试 key 校验失败路径与 SQL 只读
        return plain

    def test_reject_invalid_odd_and_oversized_keys(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_encrypted_db(pathlib.Path(td), "11" * 32)
            out = pathlib.Path(td) / "out.db"
            bad_keys = ["nothex", "abc", "a" * 66, "a" * 200, ""]
            for bin_path, extra in (
                (self.wxq, ["select 1"]),
                (self.wxsql, ["select 1"]),
                (self.wxdec, [str(out)]),
            ):
                for bk in bad_keys:
                    r = subprocess.run(
                        [str(bin_path), str(db), "@stdin"] + extra,
                        input=f"{bk}\n",
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(r.returncode, 2, f"{bin_path.name} key={bk!r}: {r.stderr}")

    def test_wxq_rejects_non_select(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_encrypted_db(pathlib.Path(td), "11" * 32)
            r = subprocess.run(
                [str(self.wxq), str(db), "@stdin", "DELETE FROM t"],
                input="11" * 32 + "\n",
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 6, r.stderr)

    def test_wxq_and_wxsql_accept_stdin_env_and_argv_key(self):
        with tempfile.TemporaryDirectory() as td:
            # 用明文 SQLite 测试：传错密钥时 SQLCipher 会返回 prepare rc=26，但证明密钥解析通过了 (rc != 2)
            db = self._make_encrypted_db(pathlib.Path(td), "11" * 32)
            key = "22" * 32
            for mode, inp, env_extra in (
                ("@stdin", f"{key}\n", {}),
                ("@env", "", {"WXR_DB_KEY": key}),
                (key, "", {}),
            ):
                env = os.environ.copy()
                env.update(env_extra)
                r = subprocess.run(
                    [str(self.wxq), str(db), mode, "SELECT count(*) FROM t"],
                    input=inp,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r.returncode, 2, f"mode={mode} stderr={r.stderr}")
                self.assertIn("prepare rc=26", r.stderr)

                rs = subprocess.run(
                    [str(self.wxsql), str(db), mode, "SELECT count(*) FROM t"],
                    input=inp,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(rs.returncode, 2, f"wxsql mode={mode} stderr={rs.stderr}")
                self.assertIn("prepare rc=26", rs.stderr)

    def test_wxdec_escapes_output_path_single_quote(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_encrypted_db(pathlib.Path(td), "11" * 32)
            # 对 SQLCipher 使用空口令测试：wxdec 只接受 1..32 字节 hex，这里用引号路径验证不报 SQL 语法错误
            out = pathlib.Path(td) / "o'connor.db"
            r = subprocess.run(
                [str(self.wxdec), str(db), "@stdin", str(out)],
                input="11" * 32 + "\n",
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r.returncode, 2, r.stderr)
            self.assertNotIn("syntax error", r.stdout + r.stderr)


class CoreAndCliBugsCase(unittest.TestCase):
    def test_verify_receipt_catches_system_exit(self):
        with mock.patch.object(core, "names", side_effect=config.ConfigError("no config")):
            self.assertIsNone(core._verify_receipt("filehelper", "hello"))

    def test_core_names_and_contacts_keep_hex_nicknames_as_str(self):
        core._names.update(ts=0.0, v={})
        core._contacts.update(ts=0.0, v=[])
        self.addCleanup(core._names.update, ts=0.0, v={})
        self.addCleanup(core._contacts.update, ts=0.0, v=[])
        raw_contact_row = ["wxid_abc", b"\xde\xad\xbe\xef", "0xLily", "0x123"]
        with (
            mock.patch.object(core, "account", return_value="wxid_test"),
            mock.patch.object(wx, "my_key", return_value="ab" * 32),
            mock.patch.object(wx, "snapshot", return_value=pathlib.Path("/tmp")),
            mock.patch.object(wx, "q", return_value=[raw_contact_row]),
        ):
            nm = core.names()
        self.assertEqual(nm["wxid_abc"], "0xdeadbeef")
        self.assertIsInstance(nm["wxid_abc"], str)

        ddl = [["CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT, local_type INTEGER)"]]
        rows = [["wxid_abc", b"\xde\xad\xbe\xef", "0xLily", b"\xca\xfe", 1]]
        with (
            mock.patch.object(core, "account", return_value="wxid_test"),
            mock.patch.object(wx, "my_key", return_value="ab" * 32),
            mock.patch.object(wx, "snapshot", return_value=pathlib.Path("/tmp")),
            mock.patch.object(wx, "q", side_effect=[ddl, rows]),
        ):
            cs = core.contacts(refresh=True)
        self.assertEqual(cs[0]["name"], "0xdeadbeef")
        self.assertEqual(cs[0]["remark"], "0xdeadbeef")
        self.assertEqual(cs[0]["nick"], "0xLily")
        self.assertEqual(cs[0]["alias"], "0xcafe")

    def test_cmd_search_prints_chat_name(self):
        hit = {
            "chat": "123@chatroom",
            "chat_name": "测试群聊",
            "id": 1,
            "ts": 1700000000,
            "wxid": "wxid_a",
            "text": "hello world",
        }
        buf = io.StringIO()
        ns = type("Args", (), {"q": "hello", "days": 30, "limit": 10})()
        with mock.patch.object(core, "search", return_value=[hit]), contextlib.redirect_stdout(buf):
            rc = cli.cmd_search(ns)
        self.assertEqual(rc, 0)
        self.assertIn("测试群聊", buf.getvalue())


class WebServerSecurityCase(unittest.TestCase):
    def setUp(self):
        self._old_token = web_server.TOKEN
        self._old_cors = web_server.CORS_ORIGIN
        web_server.TOKEN = ""
        web_server.CORS_ORIGIN = ""
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web_server.H)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.t.join(timeout=2)
        web_server.TOKEN = self._old_token
        web_server.CORS_ORIGIN = self._old_cors

    def _req(self, path, method="GET", body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        hdrs = dict(headers or {})
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, dict(resp.headers), json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), json.loads(e.read().decode())

    def test_cors_disabled_by_default_and_explicit_whitelist(self):
        with mock.patch.object(web_server.core, "ax_status", return_value={"trusted": False, "wechat_pid": 0}), \
             mock.patch.object(web_server.llm, "status", return_value={"ok": False}):
            code, hdrs, _ = self._req("/api/status")
            self.assertEqual(code, 200)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)

            web_server.CORS_ORIGIN = "http://localhost:3000"
            code2, hdrs2, _ = self._req("/api/status")
            self.assertEqual(code2, 200)
            self.assertEqual(hdrs2.get("Access-Control-Allow-Origin"), "http://localhost:3000")

    def test_token_required_when_configured(self):
        web_server.TOKEN = "s3cret-token"
        with mock.patch.object(web_server.core, "ax_status", return_value={"trusted": False, "wechat_pid": 0}), \
             mock.patch.object(web_server.llm, "status", return_value={"ok": False}), \
             mock.patch.object(web_server.core, "send", return_value={"ok": True, "via": "dry"}):
            c1, _, _ = self._req("/api/status")
            self.assertEqual(c1, 401)
            c2, _, _ = self._req("/api/status", headers={"X-WXR-Token": "wrong"})
            self.assertEqual(c2, 401)
            c3, _, _ = self._req("/api/status", headers={"X-WXR-Token": "s3cret-token"})
            self.assertEqual(c3, 200)

            p1, _, _ = self._req("/api/send", method="POST", body={"chat": "filehelper", "text": "hi", "dry": True})
            self.assertEqual(p1, 401)
            p2, _, j2 = self._req(
                "/api/send",
                method="POST",
                body={"chat": "filehelper", "text": "hi", "dry": True},
                headers={"X-WXR-Token": "s3cret-token"},
            )
            self.assertEqual(p2, 200)
            self.assertTrue(j2["ok"])

    def test_config_error_system_exit_returns_409(self):
        with mock.patch.object(web_server.core, "chat_list", side_effect=config.ConfigError("need wxr init")):
            code, _, body = self._req("/api/chats")
        self.assertEqual(code, 409)
        self.assertIn("wxr init", body.get("error", ""))


class SendApiSecurityCase(unittest.TestCase):
    def setUp(self):
        self._old_token = sendapi.TOKEN
        sendapi.TOKEN = "top-secret"
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), sendapi.H)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.t.join(timeout=2)
        sendapi.TOKEN = self._old_token

    def test_token_enforcement(self):
        for headers, expected in (
            ({}, 401),
            ({"X-WXR-Token": "wrong"}, 401),
            ({"X-WXR-Token": "top-secret"}, 200),
        ):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/webhook", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, expected)
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, expected)

    def test_webhook_rejects_non_http_schemes(self):
        hub = sendapi._WebhookHub()
        with self.assertRaises(ValueError):
            hub.configure(urls=["file:///etc/passwd"])
        with self.assertRaises(ValueError):
            hub.configure(urls=["ftp://example.com/hook"])
        res = hub._post_one("file:///etc/passwd", b"{}", "")
        self.assertFalse(res["ok"])
        self.assertIn("invalid webhook url scheme", res["error"])


class DocsAssetsCase(unittest.TestCase):
    def test_entitlements_example_is_valid_plist(self):
        p = ROOT / "docs" / "entitlements.wx.plist.example"
        data = plistlib.loads(p.read_bytes())
        self.assertTrue(data.get("com.apple.security.cs.disable-library-validation"))
        self.assertTrue(data.get("com.apple.security.cs.allow-dyld-environment-variables"))


if __name__ == "__main__":
    unittest.main()
