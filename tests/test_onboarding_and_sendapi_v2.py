"""新手指引（setup-all.sh / Makefile / doctor）与 sendapi v2 增强回归测试。"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wxr import agent as A, cli, config, sendapi  # noqa: E402


class SetupScriptAndMakefileCase(unittest.TestCase):
    def test_setup_script_syntax_and_help(self):
        script = ROOT / "tools" / "setup-all.sh"
        syn = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        hlp = subprocess.run(["bash", str(script), "--help"], capture_output=True, text=True)
        self.assertEqual(hlp.returncode, 0, hlp.stderr)
        self.assertIn("--mode keyless", hlp.stdout)
        self.assertIn("--mode full", hlp.stdout)
        self.assertIn("--clean-log", hlp.stdout)

        bad_mode = subprocess.run(["bash", str(script), "--mode", "invalid"], capture_output=True, text=True)
        self.assertEqual(bad_mode.returncode, 2)

        bad_flag = subprocess.run(["bash", str(script), "--unknown-flag"], capture_output=True, text=True)
        self.assertEqual(bad_flag.returncode, 2)

    def test_makefile_contains_onboarding_targets(self):
        mk = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("setup:", mk)
        self.assertIn("setup-keyless:", mk)
        self.assertIn("doctor:", mk)
        self.assertIn("bash tools/setup-all.sh --mode keyless", mk)
        self.assertIn("./wxr doctor", mk)


class DoctorAndInitCase(unittest.TestCase):
    def test_doctor_handles_online_agent_and_missing_config(self):
        with tempfile.TemporaryDirectory() as td:
            old_cfg = os.environ.get("WXR_CONFIG")
            old_acc = os.environ.pop("WXR_ACCOUNT", None)
            old_key = os.environ.pop("WXR_DB_KEY", None)
            os.environ["WXR_CONFIG"] = str(pathlib.Path(td) / "missing.json")
            config._CACHE.update(cfg=None, path=None)
            buf = io.StringIO()
            try:
                with mock.patch.object(A, "available", return_value=True), \
                     mock.patch.object(A, "sock_path", return_value=pathlib.Path("/tmp/fake.sock")), \
                     mock.patch.object(A, "call", return_value={"pid": 4242, "version": "4.2.2"}), \
                     contextlib.redirect_stdout(buf):
                    rc = cli.main(["doctor"])
            finally:
                if old_cfg is None:
                    os.environ.pop("WXR_CONFIG", None)
                else:
                    os.environ["WXR_CONFIG"] = old_cfg
                if old_acc is not None:
                    os.environ["WXR_ACCOUNT"] = old_acc
                if old_key is not None:
                    os.environ["WXR_DB_KEY"] = old_key
                config._CACHE.update(cfg=None, path=None)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("pid=4242", out)
            self.assertIn("make setup", out)
            self.assertIn("模式 A", out)
            self.assertIn("模式 B", out)

    def test_doctor_handles_tcc_permission_errors_gracefully(self):
        with tempfile.TemporaryDirectory() as td:
            old_cfg = os.environ.get("WXR_CONFIG")
            os.environ["WXR_CONFIG"] = str(pathlib.Path(td) / "cfg.json")
            config._CACHE.update(cfg=None, path=None)
            buf = io.StringIO()
            try:
                with mock.patch.object(A, "sock_path", side_effect=PermissionError("Operation not permitted")), \
                     mock.patch.object(cli, "_safe_exists", return_value=(False, False)), \
                     contextlib.redirect_stdout(buf):
                    rc = cli.main(["status"])
            finally:
                if old_cfg is None:
                    os.environ.pop("WXR_CONFIG", None)
                else:
                    os.environ["WXR_CONFIG"] = old_cfg
                config._CACHE.update(cfg=None, path=None)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("TCC", out)

    def test_doctor_handles_corrupt_config_json(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "bad.json"
            p.write_text("{not valid json", encoding="utf-8")
            old_cfg = os.environ.get("WXR_CONFIG")
            os.environ["WXR_CONFIG"] = str(p)
            config._CACHE.update(cfg=None, path=None)
            buf = io.StringIO()
            try:
                with mock.patch.object(A, "available", return_value=False), \
                     mock.patch.object(A, "sock_path", return_value=pathlib.Path("/tmp/none.sock")), \
                     contextlib.redirect_stdout(buf):
                    rc = cli.main(["doctor"])
            finally:
                if old_cfg is None:
                    os.environ.pop("WXR_CONFIG", None)
                else:
                    os.environ["WXR_CONFIG"] = old_cfg
                config._CACHE.update(cfg=None, path=None)
            self.assertEqual(rc, 0)
            self.assertIn("读取失败", buf.getvalue())

    def test_init_accepts_key_from_stdin(self):
        fake_key = "ab" * 32
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "config.json"
            old_cfg = os.environ.get("WXR_CONFIG")
            os.environ["WXR_CONFIG"] = str(p)
            config._CACHE.update(cfg=None, path=None)
            buf = io.StringIO()
            try:
                with mock.patch.object(sys, "stdin", io.StringIO(f"{fake_key}\n")), \
                     contextlib.redirect_stdout(buf):
                    rc = cli.main(["init", "--account", "wxid_example_0001", "--key", "@stdin", "--no-verify"])
                saved = json.loads(p.read_text(encoding="utf-8"))
                mode = p.stat().st_mode & 0o777
            finally:
                if old_cfg is None:
                    os.environ.pop("WXR_CONFIG", None)
                else:
                    os.environ["WXR_CONFIG"] = old_cfg
                config._CACHE.update(cfg=None, path=None)
            self.assertEqual(rc, 0)
            self.assertEqual(saved["account"], "wxid_example_0001")
            self.assertEqual(saved["key"], fake_key)
            self.assertEqual(mode, 0o600)
            self.assertNotIn(fake_key, buf.getvalue())

    def test_setup_check_only_runs_doctor(self):
        buf = io.StringIO()
        with mock.patch.object(cli, "cmd_status", return_value=0) as mstat, \
             contextlib.redirect_stdout(buf):
            rc = cli.main(["setup", "--check-only"])
        self.assertEqual(rc, 0)
        mstat.assert_called_once()

    def test_init_auto_detects_account_and_from_wxkeys_clean_log(self):
        fake_key = "cd" * 32
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            cfg_p = tdp / "config.json"
            log_p = tdp / "wxkeys.log"
            log_p.write_text(
                f"PBKDF2 foo pwlen=32 rounds=256000 saltlen=16\n  pw={fake_key}\n",
                encoding="utf-8",
            )
            old_cfg = os.environ.get("WXR_CONFIG")
            os.environ["WXR_CONFIG"] = str(cfg_p)
            config._CACHE.update(cfg=None, path=None)
            buf = io.StringIO()
            try:
                from wxr import wx as wx_mod
                with mock.patch.object(wx_mod, "detect_account", return_value="wxid_example_0001", create=True), \
                     contextlib.redirect_stdout(buf):
                    rc = cli.main([
                        "init", "--from-wxkeys", "--wxkeys-log", str(log_p),
                        "--clean-log", "--no-verify",
                    ])
                saved = json.loads(cfg_p.read_text(encoding="utf-8"))
                log_exists = log_p.exists()
            finally:
                if old_cfg is None:
                    os.environ.pop("WXR_CONFIG", None)
                else:
                    os.environ["WXR_CONFIG"] = old_cfg
                config._CACHE.update(cfg=None, path=None)
            self.assertEqual(rc, 0)
            self.assertEqual(saved["account"], "wxid_example_0001")
            self.assertEqual(saved["key"], fake_key)
            self.assertFalse(log_exists)
            self.assertNotIn(fake_key, buf.getvalue())


class SendApiV2EnhancementsCase(unittest.TestCase):
    def setUp(self):
        self._old_token = sendapi.TOKEN
        self._old_cors = sendapi.CORS_ORIGIN
        self._old_hub = sendapi._SYNC_HUB
        self._old_wh = sendapi._WEBHOOK
        sendapi.TOKEN = ""
        sendapi.CORS_ORIGIN = ""
        sendapi._SYNC_HUB = sendapi._RealtimeSyncHub(history_size=512)
        sendapi._WEBHOOK = sendapi._WebhookHub()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), sendapi.H)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        sendapi._SYNC_HUB.stop()
        self.srv.shutdown()
        self.srv.server_close()
        self.t.join(timeout=2)
        sendapi.TOKEN = self._old_token
        sendapi.CORS_ORIGIN = self._old_cors
        sendapi._SYNC_HUB = self._old_hub
        sendapi._WEBHOOK = self._old_wh

    def _req(self, path, method="GET", body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = dict(headers or {})
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), json.loads(e.read().decode("utf-8"))

    def test_request_id_and_structured_error_codes(self):
        # Custom valid X-Request-ID echoed on header & body
        c, h, j = self._req("/api/nope", headers={"X-Request-ID": "my-trace-001"})
        self.assertEqual(c, 404)
        self.assertEqual(h.get("X-Request-ID"), "my-trace-001")
        self.assertEqual(j.get("request_id"), "my-trace-001")
        self.assertEqual(j.get("error_code"), "NOT_FOUND")

        # Invalid X-Request-ID replaced with generated req-*
        c2, h2, j2 = self._req("/api/nope", headers={"X-Request-ID": "bad trace with spaces"})
        self.assertEqual(c2, 404)
        self.assertTrue((h2.get("X-Request-ID") or "").startswith("req-"))
        self.assertEqual(h2.get("X-Request-ID"), j2.get("request_id"))

        # 503 includes Retry-After + retry_after_seconds + AGENT_UNAVAILABLE
        with mock.patch.object(sendapi, "_agent", return_value=(None, {"code": 7, "error": "down"})):
            c3, h3, j3 = self._req("/api/status")
        self.assertEqual(c3, 503)
        self.assertEqual(j3.get("error_code"), "AGENT_UNAVAILABLE")
        self.assertEqual(j3.get("retry_after_seconds"), 2)
        self.assertEqual(h3.get("Retry-After"), "2")

        # 401 UNAUTHORIZED
        sendapi.TOKEN = "secret"
        c4, _, j4 = self._req("/api/webhook")
        self.assertEqual(c4, 401)
        self.assertEqual(j4.get("error_code"), "UNAUTHORIZED")
        sendapi.TOKEN = ""

        # 400 BAD_REQUEST
        c5, _, j5 = self._req("/api/search")
        self.assertEqual(c5, 400)
        self.assertEqual(j5.get("error_code"), "BAD_REQUEST")

        # Keep-alive requests must not reuse stale X-Request-ID
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            conn.request("GET", "/api/nope", headers={"X-Request-ID": "first-req"})
            r1 = conn.getresponse()
            r1.read()
            id1 = r1.getheader("X-Request-ID")
            conn.request("GET", "/api/nope")
            r2 = conn.getresponse()
            r2.read()
            id2 = r2.getheader("X-Request-ID")
        finally:
            conn.close()
        self.assertEqual(id1, "first-req")
        self.assertNotEqual(id1, id2)
        self.assertTrue((id2 or "").startswith("req-"))

    def test_sse_resumption_after_seq_and_last_event_id_and_gap(self):
        hub = sendapi._SYNC_HUB
        hub._self_wxid = "wxid_example_self"
        with mock.patch.object(sendapi, "_lookup_display_name", return_value="示例会话"):
            for seq, chat in ((1, "wxid_example_0001"), (2, "123456@chatroom"), (3, "wxid_example_0001")):
                ev = hub._normalize_event({
                    "seq": seq,
                    "msg_id": 100 + seq,
                    "new_msg_id": 8287051121387889000 + seq,
                    "msg_seq": seq,
                    "msg_type": 1,
                    "create_time": 1798100000 + seq,
                    "from_user": chat,
                    "to_user": "wxid_example_self",
                    "sender": "wxid_example_0001",
                    "text": f"m{seq}",
                    "raw_content": f"m{seq}",
                })
                hub._record_event(ev)

        def read_sse(path: str, headers=None):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
            frames = []
            cur_id = None
            with urllib.request.urlopen(req, timeout=5) as r:
                for raw in r:
                    line = raw.decode("utf-8").strip()
                    if line.startswith("id: "):
                        cur_id = line[4:]
                    elif line.startswith("data: "):
                        frames.append((cur_id, json.loads(line[6:])))
                        cur_id = None
            return frames

        with mock.patch.object(A, "available", return_value=True), \
             mock.patch.object(sendapi, "_agent", return_value=({"hooked": True, "seq": 3}, None)), \
             mock.patch.object(hub, "ensure_started", return_value=None):
            # Resume via after_seq=1
            frames = read_sse("/api/events?mode=sync&after_seq=1&seconds=0.1")
            hello = frames[0][1]
            self.assertEqual(hello["type"], "hello")
            self.assertTrue(hello["resumed"])
            self.assertFalse(hello["gap"])
            self.assertEqual(hello["replayed"], 2)
            self.assertEqual(hello["earliest_seq"], 1)
            self.assertEqual([(fid, ev["seq"]) for fid, ev in frames[1:]], [("2", 2), ("3", 3)])

            # Resume via Last-Event-ID header + chat filter
            frames2 = read_sse(
                "/api/events?mode=sync&chat=wxid_example_0001&seconds=0.1",
                headers={"Last-Event-ID": "1"},
            )
            self.assertEqual(frames2[0][1]["replayed"], 1)
            self.assertEqual([(fid, ev["seq"]) for fid, ev in frames2[1:]], [("3", 3)])

            # Sync status exposes buffered & earliest_seq
            sc, _, sj = self._req("/api/sync/status")
            self.assertEqual(sc, 200)
            self.assertEqual(sj["hub"]["buffered"], 3)
            self.assertEqual(sj["hub"]["earliest_seq"], 1)

            # Gap detection when buffer evicts older events
            small_hub = sendapi._RealtimeSyncHub(history_size=2)
            for seq in (10, 11, 12):
                small_hub._record_event({"type": "message", "seq": seq, "chat": "wxid_example_0001"})
            sendapi._SYNC_HUB = small_hub
            frames3 = read_sse("/api/events?mode=sync&after_seq=5&seconds=0.1")
            hello3 = frames3[0][1]
            self.assertFalse(hello3["resumed"])
            self.assertTrue(hello3["gap"])
            self.assertEqual(hello3["earliest_seq"], 11)
            self.assertEqual([ev["seq"] for _, ev in frames3[1:]], [11, 12])

    def test_webhook_events_filter_v2_signing_and_recent_deliveries(self):
        received = []
        done = threading.Event()

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                lower_hdrs = {k.lower(): v for k, v in self.headers.items()}
                received.append((lower_hdrs, raw, json.loads(raw.decode("utf-8"))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
                done.set()

        wh_srv = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        wh_port = wh_srv.server_address[1]
        threading.Thread(target=wh_srv.serve_forever, daemon=True).start()
        try:
            # Invalid events rejected with 400
            bad_c, _, bad_j = self._req("/api/webhook", method="POST", body={"events": 123})
            self.assertEqual(bad_c, 400)
            self.assertEqual(bad_j["error_code"], "BAD_REQUEST")

            bad_c2, _, _ = self._req("/api/webhook", method="POST", body={"events": ["group", 42]})
            self.assertEqual(bad_c2, 400)

            secret = "wh-test-secret"
            with mock.patch.object(sendapi._SYNC_HUB, "ensure_started", return_value=None):
                c, _, j = self._req("/api/webhook", method="POST", body={
                    "url": f"http://127.0.0.1:{wh_port}/hook",
                    "secret": secret,
                    "messageTypes": "group, msg_type:49",
                })
            self.assertEqual(c, 200)
            self.assertEqual(j["events"], ["group", "msg_type:49"])

            # Private text message should be filtered out
            sendapi._WEBHOOK.dispatch({
                "type": "message",
                "source": "newsync",
                "seq": 1,
                "chat_kind": "private",
                "msg_type": 1,
                "kind": "文本",
                "mine": False,
                "text": "should not pass",
            })
            # Group message should pass
            sendapi._WEBHOOK.dispatch({
                "type": "message",
                "source": "newsync",
                "seq": 2,
                "chat_kind": "group",
                "msg_type": 1,
                "kind": "文本",
                "mine": False,
                "text": "secret body must not appear in recent_deliveries",
            })

            self.assertTrue(done.wait(timeout=5.0), "filtered group webhook was not delivered")
            time.sleep(0.15)
            self.assertEqual(len(received), 1)
            hdrs, raw, body = received[0]
            self.assertEqual(body["seq"], 2)

            # Verify v1 signature preserved
            want_v1 = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
            self.assertEqual(hdrs.get("x-wxr-signature"), want_v1)

            # Verify v2 signature headers
            dlv_id = hdrs.get("x-wxr-delivery") or ""
            ts_ms = hdrs.get("x-wxr-timestamp-ms") or ""
            self.assertTrue(dlv_id.startswith("dlv-"))
            self.assertEqual(hdrs.get("x-wxr-signature-version"), "v2")
            v2_input = f"{ts_ms}.{dlv_id}.".encode("utf-8") + raw
            want_v2 = "sha256=" + hmac.new(secret.encode("utf-8"), v2_input, hashlib.sha256).hexdigest()
            self.assertEqual(hdrs.get("x-wxr-signature-v2"), want_v2)

            # Check GET /api/webhook recent_deliveries is sanitized
            gc, _, gj = self._req("/api/webhook")
            self.assertEqual(gc, 200)
            self.assertEqual(len(gj["recent_deliveries"]), 1)
            entry = gj["recent_deliveries"][0]
            self.assertEqual(entry["delivery_id"], dlv_id)
            self.assertEqual(entry["seq"], 2)
            self.assertTrue(entry["ok"])
            self.assertEqual(entry["status"], 200)
            self.assertNotIn("secret", entry)
            self.assertNotIn("text", entry)
            self.assertNotIn(secret, json.dumps(gj["recent_deliveries"]))
            self.assertNotIn("secret body", json.dumps(gj["recent_deliveries"]))
        finally:
            wh_srv.shutdown()
            wh_srv.server_close()

    def test_normalize_event_preparsed_context_and_meta(self):
        hub = sendapi._SYNC_HUB
        hub._self_wxid = "wxid_example_self"
        big_id = 8287051121387889586  # > 2^53
        with mock.patch.object(sendapi, "_lookup_display_name", return_value="测试对象"):
            ev_group = hub._normalize_event({
                "seq": 10,
                "msg_id": 123,
                "new_msg_id": big_id,
                "msg_seq": 456,
                "msg_type": 49,
                "create_time": 1798102494,
                "from_user": "123456@chatroom",
                "to_user": "wxid_example_self",
                "sender": "wxid_example_0001",
                "text": "引用回复内容",
                "raw_content": "<msg><appmsg><title><![CDATA[  测试引用标题  ]]></title><type>57</type></appmsg></msg>",
            })
            self.assertEqual(ev_group["chat_kind"], "group")
            self.assertEqual(ev_group["reply_context"]["new_msg_id"], str(big_id))
            self.assertIsInstance(ev_group["reply_context"]["new_msg_id"], str)
            self.assertEqual(ev_group["event_meta"]["subtype"], "quote")
            self.assertEqual(ev_group["event_meta"]["app_type"], 57)
            self.assertEqual(ev_group["event_meta"]["title"], "测试引用标题")

            ev_bad_xml = hub._normalize_event({
                "seq": 11,
                "msg_type": 49,
                "from_user": "gh_example",
                "to_user": "wxid_example_self",
                "raw_content": "<msg><appmsg><broken",
            })
            self.assertEqual(ev_bad_xml["chat_kind"], "official")

            ev_friend_req = hub._normalize_event({
                "seq": 12,
                "msg_type": 37,
                "from_user": "wxid_example_0002",
                "to_user": "wxid_example_self",
            })
            self.assertEqual(ev_friend_req["chat_kind"], "private")
            self.assertEqual(ev_friend_req["event_meta"]["subtype"], "friend_request")

            ev_sys = hub._normalize_event({
                "seq": 13,
                "msg_type": 42,
                "from_user": "filehelper",
                "to_user": "wxid_example_self",
            })
            self.assertEqual(ev_sys["chat_kind"], "system")
            self.assertEqual(ev_sys["event_meta"]["subtype"], "contact_card")


if __name__ == "__main__":
    unittest.main()
