"""Wave 2 消息发送链路深度优化回归测试（离线、无真实微信/密钥）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wxr import agent as A, cli, mcp, sendapi  # noqa: E402


class SendOptimizationsCase(unittest.TestCase):
    def setUp(self):
        self._old_token = sendapi.TOKEN
        self._old_min_ms = sendapi.SEND_MIN_INTERVAL_MS
        self._old_idem = sendapi._IDEMPOTENCY
        self._old_rl = sendapi._RATE_LIMITER
        sendapi.TOKEN = ""
        sendapi.SEND_MIN_INTERVAL_MS = 0
        sendapi._IDEMPOTENCY = sendapi._IdempotencyStore(ttl_sec=60.0, max_entries=16)
        sendapi._RATE_LIMITER = sendapi._SendRateLimiter()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), sendapi.H)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.t.join(timeout=2)
        sendapi.TOKEN = self._old_token
        sendapi.SEND_MIN_INTERVAL_MS = self._old_min_ms
        sendapi._IDEMPOTENCY = self._old_idem
        sendapi._RATE_LIMITER = self._old_rl

    def _post(self, path: str, body: dict):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), json.loads(e.read().decode("utf-8"))

    def test_idempotency_hit_and_conflict_and_validation(self):
        calls = []

        def fake_agent(op, timeout=20.0, **params):
            calls.append((op, params))
            return {"via": "cgi", "msg_id": 10, "new_msg_id": 8287051121387889586, "wxid": params.get("wxid") or params["chat"]}, None

        with mock.patch.object(sendapi, "_agent", side_effect=fake_agent), \
             mock.patch.object(sendapi, "_receipt", return_value=None):
            c1, _, j1 = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "hello once",
                "client_request_id": "idem-001",
            })
            self.assertEqual(c1, 200)
            self.assertFalse(j1["deduplicated"])
            self.assertEqual(j1["client_request_id"], "idem-001")
            self.assertEqual(j1["chat_kind"], "system")
            self.assertEqual(j1["new_msg_id_str"], "8287051121387889586")
            self.assertEqual(len(calls), 1)

            # Same id + same payload => cached, no second agent call
            c2, _, j2 = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "hello once",
                "client_request_id": "idem-001",
            })
            self.assertEqual(c2, 200)
            self.assertTrue(j2["deduplicated"])
            self.assertEqual(len(calls), 1)

            # Same id + different payload => 409 IDEMPOTENCY_CONFLICT
            c3, _, j3 = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "hello DIFFERENT",
                "client_request_id": "idem-001",
            })
            self.assertEqual(c3, 409)
            self.assertEqual(j3["error_code"], "IDEMPOTENCY_CONFLICT")
            self.assertEqual(len(calls), 1)

            # Invalid client_request_id => 400
            c4, _, j4 = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "bad id",
                "client_request_id": "bad id with spaces",
            })
            self.assertEqual(c4, 400)
            self.assertEqual(j4["error_code"], "BAD_REQUEST")

    def test_rate_limiter_429_and_dry_and_replay_bypass(self):
        sendapi.SEND_MIN_INTERVAL_MS = 500
        calls = []

        def fake_agent(op, timeout=20.0, **params):
            calls.append(params)
            return {"via": "cgi", "msg_id": len(calls), "new_msg_id": 100 + len(calls)}, None

        with mock.patch.object(sendapi, "_agent", side_effect=fake_agent), \
             mock.patch.object(sendapi, "_receipt", return_value=None):
            c1, _, j1 = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "first",
                "client_request_id": "rl-1",
            })
            self.assertEqual(c1, 200)

            # Immediate replay of rl-1 bypasses rate limiter
            c_rep, _, j_rep = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "first",
                "client_request_id": "rl-1",
            })
            self.assertEqual(c_rep, 200)
            self.assertTrue(j_rep["deduplicated"])

            # Immediate dry bypasses rate limiter
            c_dry, _, _ = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "dry",
                "dry": True,
            })
            self.assertEqual(c_dry, 200)

            # Immediate real send hits 429
            c2, h2, j2 = self._post("/api/send", {
                "wxid": "filehelper",
                "text": "second too fast",
            })
            self.assertEqual(c2, 429)
            self.assertEqual(j2["error_code"], "RATE_LIMITED")
            self.assertGreaterEqual(j2["retry_after_seconds"], 1)
            self.assertGreaterEqual(j2["retry_after_ms"], 1)
            self.assertEqual(h2.get("Retry-After"), str(j2["retry_after_seconds"]))

    def test_group_at_mention_and_non_group_rejection(self):
        calls = []

        def fake_agent(op, timeout=20.0, **params):
            calls.append(params)
            return {"via": params["via"], "msg_id": 7, "new_msg_id": 77}, None

        with mock.patch.object(sendapi, "_agent", side_effect=fake_agent), \
             mock.patch.object(sendapi, "_receipt", return_value=None):
            # Non-group rejected
            c_bad, _, j_bad = self._post("/api/send", {
                "wxid": "wxid_example_0001",
                "text": "hi",
                "at_list": ["wxid_example_0002"],
            })
            self.assertEqual(c_bad, 400)
            self.assertEqual(j_bad["error_code"], "BAD_REQUEST")

            # Invalid XML chars in wxid rejected
            c_xml, _, _ = self._post("/api/send", {
                "wxid": "123456@chatroom",
                "text": "hi",
                "at_list": ["bad<wxid>"],
            })
            self.assertEqual(c_xml, 400)

            # Group with via=core auto-routes to cgi with msg_source
            c_ok, _, j_ok = self._post("/api/send", {
                "wxid": "123456@chatroom",
                "text": "@all 同步进度",
                "mentions": ["notify@all", "wxid_example_0001", "wxid_example_0001"],
                "via": "core",
            })
            self.assertEqual(c_ok, 200)
            self.assertEqual(j_ok["chat_kind"], "group")
            self.assertEqual(j_ok["at_list"], ["notify@all", "wxid_example_0001"])
            self.assertEqual(calls[0]["via"], "cgi")
            self.assertEqual(
                calls[0]["msg_source"],
                "<msgsource><atuserlist>notify@all,wxid_example_0001</atuserlist></msgsource>",
            )

    def test_quote_modes_and_prefix_fallback(self):
        reply_ctx = {
            "chat": "123456@chatroom",
            "new_msg_id": "8287051121387889586",
            "msg_type": 1,
            "sender": "wxid_example_0001",
            "sender_name": "示例张三",
            "text": "原来的长消息<内容>&测试",
        }
        calls = []

        def fake_agent(op, timeout=20.0, **params):
            calls.append((op, params))
            if op == "rawcgi":
                return {"task_id": 9, "ret": 0}, None
            return {"via": params["via"], "msg_id": 1, "new_msg_id": 999}, None

        with mock.patch.object(sendapi, "_agent", side_effect=fake_agent), \
             mock.patch.object(sendapi, "_receipt", return_value=None):
            # Default without opt-in => 422 QUOTE_NOT_ENABLED
            c_dis, _, j_dis = self._post("/api/send", {
                "wxid": "123456@chatroom",
                "text": "收到",
                "reply_context": reply_ctx,
            })
            self.assertEqual(c_dis, 422)
            self.assertEqual(j_dis["error_code"], "QUOTE_NOT_ENABLED")
            self.assertIn("<type>57</type>", j_dis["appmsg_xml"])
            self.assertIn("&lt;内容&gt;&amp;测试", j_dis["appmsg_xml"])
            self.assertEqual(len(calls), 0)

            # Dry check returns quote_ready
            c_dry, _, j_dry = self._post("/api/send", {
                "wxid": "123456@chatroom",
                "text": "收到",
                "reply_context": reply_ctx,
                "dry": True,
            })
            self.assertEqual(c_dry, 200)
            self.assertTrue(j_dry["quote_ready"])

            # Explicit quote_fallback sends readable text prefix
            c_pre, _, j_pre = self._post("/api/send", {
                "wxid": "123456@chatroom",
                "text": "收到",
                "reply_context": reply_ctx,
                "quote_fallback": True,
            })
            self.assertEqual(c_pre, 200)
            self.assertEqual(j_pre["quote_applied"], "text_prefix")
            self.assertIn("示例张三", calls[0][1]["text"])
            self.assertIn("收到", calls[0][1]["text"])

            # Explicit rawcgi mode calls sendappmsg (222)
            c_raw, _, j_raw = self._post("/api/send", {
                "wxid": "123456@chatroom",
                "text": "收到",
                "reply_context": reply_ctx,
                "quote_mode": "rawcgi",
            })
            self.assertEqual(c_raw, 200)
            self.assertEqual(j_raw["quote_applied"], "rawcgi")
            self.assertEqual(calls[1][0], "rawcgi")
            self.assertEqual(calls[1][1]["cmdid"], 222)

    def test_chunking_respects_chars_and_bytes_and_stops_on_error(self):
        # CJK byte limit test: 10000 Chinese chars = 30000 UTF-8 bytes > 24000
        long_cjk = ("你好世界。" * 2000)
        chunks = sendapi._chunk_text(long_cjk, max_chars=8000, max_bytes=24000)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), long_cjk)
        for ch in chunks:
            self.assertLessEqual(len(ch.encode("utf-8")), 24000)

        # HTTP split_long sends msg_source only on chunk 0 and stops on error
        sent_params = []

        def fake_agent(op, timeout=20.0, **params):
            sent_params.append(params)
            if len(sent_params) == 2:
                return None, {"code": 4, "error": "boom"}
            return {"via": "cgi", "msg_id": len(sent_params), "new_msg_id": 500 + len(sent_params)}, None

        text = ("A" * 80 + "\n\n") * 4  # ~328 chars
        with mock.patch.object(sendapi, "_agent", side_effect=fake_agent), \
             mock.patch.object(sendapi, "_receipt", return_value=None):
            c, _, j = self._post("/api/send", {
                "wxid": "123456@chatroom",
                "text": text,
                "at_list": ["wxid_example_0001"],
                "split_long": True,
                "max_chars": 120,
            })
        self.assertEqual(c, 500)
        self.assertTrue(j["chunked"])
        self.assertEqual(len(sent_params), 2)
        self.assertIn("msg_source", sent_params[0])
        self.assertNotIn("msg_source", sent_params[1])
        self.assertEqual(len(j["chunks"]), 2)
        self.assertTrue(j["chunks"][0]["ok"])
        self.assertFalse(j["chunks"][1]["ok"])

    def test_batch_prevalidates_before_sending(self):
        calls = []

        def fake_agent(op, timeout=20.0, **params):
            calls.append(params)
            return {"via": "cgi", "msg_id": len(calls), "new_msg_id": 700 + len(calls)}, None

        with mock.patch.object(sendapi, "_agent", side_effect=fake_agent), \
             mock.patch.object(sendapi, "_receipt", return_value=None):
            # Item 1 is invalid => ZERO items sent
            c_bad, _, j_bad = self._post("/api/send/batch", {
                "items": [
                    {"wxid": "filehelper", "text": "valid"},
                    {"wxid": "filehelper", "text": ""},
                ]
            })
            self.assertEqual(c_bad, 400)
            self.assertEqual(j_bad["invalid_index"], 1)
            self.assertEqual(len(calls), 0)

            # Cap enforcement (>20 rejected)
            c_cap, _, _ = self._post("/api/send/batch", {
                "items": [{"wxid": "filehelper", "text": f"m{i}"} for i in range(21)]
            })
            self.assertEqual(c_cap, 400)
            self.assertEqual(len(calls), 0)

            # Invalid delay_ms rejected
            c_del, _, _ = self._post("/api/send/batch", {
                "items": [{"wxid": "filehelper", "text": "ok"}],
                "delay_ms": 9999,
            })
            self.assertEqual(c_del, 400)

            # Valid batch succeeds
            c_ok, _, j_ok = self._post("/api/send/batch", {
                "items": [
                    {"wxid": "filehelper", "text": "one", "client_request_id": "b1"},
                    {"wxid": "123456@chatroom", "text": "two", "at_list": ["wxid_example_0001"]},
                ],
                "dry": True,
            })
            self.assertEqual(c_ok, 200)
            self.assertTrue(j_ok["ok"])
            self.assertEqual((j_ok["total"], j_ok["succeeded"], j_ok["failed"]), (2, 2, 0))
            self.assertEqual(len(calls), 2)

    def test_agent_send_forwards_msg_source_only_when_set(self):
        with mock.patch.object(A, "call", return_value={"ok": True}) as mcall:
            A.send("123456@chatroom", "hi", msg_source="<msgsource/>")
            self.assertEqual(mcall.call_args.kwargs["msg_source"], "<msgsource/>")
            A.send("filehelper", "hi")
            self.assertIsNone(mcall.call_args.kwargs["msg_source"])

    def test_mcp_send_text_and_batch_allowlist(self):
        cfg = mcp.McpConfig(base_url="http://127.0.0.1:8779", profile="assistant", allow_chats=["filehelper"])
        tool_names = [t["name"] for t in mcp.allowed_tools(cfg)]
        self.assertIn("wx_send_batch", tool_names)

        with mock.patch.object(mcp, "_http_call", return_value={"ok": True}) as mhttp:
            mcp.execute_tool(cfg, "wx_send_text", {
                "chat": "filehelper",
                "text": "hi",
                "split_long": True,
                "max_chars": 500,
                "client_request_id": "mcp-1",
            })
            self.assertEqual(mhttp.call_args.kwargs["body"]["client_request_id"], "mcp-1")
            self.assertTrue(mhttp.call_args.kwargs["body"]["split_long"])

            # Batch rejects disallowed target before any HTTP call
            mhttp.reset_mock()
            with self.assertRaises(ValueError):
                mcp.execute_tool(cfg, "wx_send_batch", {
                    "items": [
                        {"chat": "filehelper", "text": "ok"},
                        {"chat": "wxid_example_blocked", "text": "nope"},
                    ]
                })
            mhttp.assert_not_called()

    def test_catalog_js_lists_batch_and_presets(self):
        js = (ROOT / "src" / "wxr" / "sendapi_ui" / "js" / "catalog.js").read_text(encoding="utf-8")
        self.assertIn("/api/send/batch", js)
        self.assertIn("at_list", js)
        self.assertIn("split_long", js)
        self.assertIn("client_request_id", js)

    def test_cli_send_advanced_flags_route_to_sendapi(self):
        buf = io.StringIO()
        with mock.patch.object(sendapi, "_execute_send_one", return_value=({"ok": True, "via": "dry"}, 200, None)) as mexec, \
             contextlib.redirect_stdout(buf):
            rc = cli.main([
                "send", "--chat", "123456@chatroom", "--text", "hi",
                "--at", "wxid_example_0001,notify@all", "--split-long", "--idempotency-key", "cli-1", "--dry",
            ])
        self.assertEqual(rc, 0)
        payload = mexec.call_args.args[0]
        self.assertEqual(payload["at_list"], ["wxid_example_0001", "notify@all"])
        self.assertTrue(payload["split_long"])
        self.assertEqual(payload["client_request_id"], "cli-1")

    def test_media_path_traversal_blocked_and_webhook_url_sanitized(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/media/file?path=/etc/passwd"
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        c_out, _, _ = self._post("/api/media/decode", {
            "data_b64": "AAAA",
            "out_path": "/tmp/wxr_should_not_write.bin",
        })
        self.assertEqual(c_out, 403)

        self.assertEqual(
            sendapi._sanitize_delivery_url("https://user:pass@example.com:8443/hook?token=secret#frag"),
            "https://example.com:8443/hook",
        )


if __name__ == "__main__":
    unittest.main()
