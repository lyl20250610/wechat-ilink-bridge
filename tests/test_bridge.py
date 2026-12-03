"""Local mock-server tests for ilink.py — no real WeChat account involved."""
import base64
import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ilink  # noqa: E402

CAPTURED = []
QR_STATUS_SEQUENCE = [
    {"status": "wait"},
    {"status": "scaned"},
    {"status": "confirmed", "bot_token": "TEST_TOKEN", "ilink_bot_id": "bot@im.bot",
     "ilink_user_id": "owner@im.wechat", "baseurl": None},
]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if self.path.startswith("/upload"):
            # CDN upload: raw AES ciphertext, no JSON. The download
            # reference comes back in the x-encrypted-param header,
            # exactly as the real CDN does.
            CAPTURED.append((self.path, dict(self.headers), raw))
            self.send_response(200)
            self.send_header("x-encrypted-param", "dl-param-1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.loads(raw) if raw else {}
        CAPTURED.append((self.path, dict(self.headers), body))
        if "getuploadurl" in self.path:
            if body.get("media_type") == 1:
                # Image case: gateway returns a full upload URL.
                port = self.server.server_address[1]
                self._json({
                    "upload_param": "",
                    "upload_full_url": (
                        f"http://127.0.0.1:{port}/upload?"
                        f"encrypted_query_param=full-param"
                        f"&filekey={body.get('filekey')}"),
                })
            else:
                # File case: only upload_param; client must build the
                # CDN URL from it (cdn-url.ts fallback).
                self._json({"upload_param": "up-param-1",
                            "upload_full_url": ""})
        elif "get_bot_qrcode" in self.path:
            self._json({"qrcode": "qr-123",
                        "qrcode_img_content": "https://example.test/qr"})
        elif "getupdates" in self.path:
            if body.get("get_updates_buf") == "":
                self._json({
                    "ret": 0, "get_updates_buf": "cursor-2",
                    "msgs": [{
                        "message_id": 42, "message_type": 1,
                        "from_user_id": "owner@im.wechat",
                        "context_token": "ctx-1", "create_time_ms": 123,
                        "item_list": [{"type": 1,
                                       "text_item": {"text": "你好"}}],
                    }, {
                        "message_id": 43, "message_type": 1,
                        "from_user_id": "stranger@im.wechat",
                        "context_token": "ctx-x",
                        "item_list": [{"type": 1,
                                       "text_item": {"text": "ignore me"}}],
                    }],
                })
            else:
                self._json({"ret": 0, "get_updates_buf": "cursor-2", "msgs": []})
        elif "sendmessage" in self.path:
            self._json({"ret": 0})
        else:
            self._json({})

    def do_GET(self):
        CAPTURED.append((self.path, dict(self.headers), None))
        if self.path.startswith("/download"):
            # CDN download: raw AES ciphertext bytes keyed by
            # encrypted_query_param, exactly as the real CDN serves.
            from urllib.parse import parse_qs, urlparse
            param = parse_qs(urlparse(self.path).query).get(
                "encrypted_query_param", [""])[0]
            blob = Handler.DOWNLOAD_BLOBS.get(param)
            if blob is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
        elif "get_qrcode_status" in self.path:
            idx = min(Handler.qr_calls, len(QR_STATUS_SEQUENCE) - 1)
            Handler.qr_calls += 1
            self._json(QR_STATUS_SEQUENCE[idx])
        else:
            self._json({})


Handler.qr_calls = 0
Handler.DOWNLOAD_BLOBS = {}


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp()
        base = f"http://127.0.0.1:{cls.port}"
        os.environ["ILINK_BASE_URL"] = base
        ilink.FIXED_LOGIN_BASE_URL = base
        for name in ("BRIDGE_HOME",):
            pass
        ilink.STATE_DIR = os.path.join(cls.tmp, "state")
        ilink.INBOX_DIR = os.path.join(cls.tmp, "inbox")
        ilink.INBOX_MEDIA_DIR = os.path.join(cls.tmp, "inbox_media")
        ilink.OUTBOX_DIR = os.path.join(cls.tmp, "outbox")
        ilink.PROCESSED_DIR = os.path.join(cls.tmp, "processed")
        ilink.SESSION_FILE = os.path.join(ilink.STATE_DIR, "session.json")
        ilink.PENDING_LOGIN_FILE = os.path.join(ilink.STATE_DIR, "pending_login.json")
        ilink.CURSOR_FILE = os.path.join(ilink.STATE_DIR, "cursor.txt")
        ilink.HEARTBEAT_FILE = os.path.join(ilink.STATE_DIR, "last_poll.txt")
        ilink.CONTEXT_FILE = os.path.join(ilink.STATE_DIR, "context.json")
        ilink.EXPIRED_FLAG = os.path.join(ilink.STATE_DIR, "session_expired")
        ilink.SENT_LEDGER_FILE = os.path.join(ilink.STATE_DIR,
                                              "sent_ledger.json")
        # Point the CDN base at the mock server so no real upload happens.
        ilink.CDN_BASE_URL = base

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_1_login_flow_saves_session_0600(self):
        rc = ilink.cmd_login()
        self.assertEqual(rc, 0)
        session = ilink.load_session()
        self.assertEqual(session["ilink_bot_id"], "bot@im.bot")
        self.assertEqual(session["ilink_user_id"], "owner@im.wechat")
        mode = oct(os.stat(ilink.SESSION_FILE).st_mode)[-3:]
        self.assertEqual(mode, "600")
        # token must never be printed by the module API surface we used
        qr_posts = [c for c in CAPTURED if "get_bot_qrcode" in c[0]]
        self.assertTrue(qr_posts)
        self.assertIn("bot_type=3", qr_posts[0][0])
        self.assertEqual(qr_posts[0][2], {"local_token_list": []})

    def test_2_poll_writes_only_owner_message_and_cursor(self):
        session = ilink.load_session()
        written = ilink.poll_once(session)
        self.assertEqual(written, 1)  # stranger filtered out
        files = [n for n in os.listdir(ilink.INBOX_DIR) if n.endswith(".json")]
        self.assertEqual(len(files), 1)
        with open(os.path.join(ilink.INBOX_DIR, files[0])) as f:
            record = json.load(f)
        self.assertEqual(record["text"], "你好")
        self.assertEqual(record["context_token"], "ctx-1")
        with open(ilink.CURSOR_FILE) as f:
            self.assertEqual(f.read(), "cursor-2")
        # Every poll attempt touches the heartbeat file for the watchdog.
        self.assertTrue(os.path.exists(ilink.HEARTBEAT_FILE))

    def test_3_remote_disconnect_is_silent(self):
        # The gateway closing a long-poll without a response must not
        # raise, must not be logged as an error, and still counts as a
        # poll attempt for the heartbeat.
        session = ilink.load_session()
        real_get_updates = ilink.get_updates
        ilink.get_updates = lambda s, c: (_ for _ in ()).throw(
            http.client.RemoteDisconnected(
                "Remote end closed connection without response"))
        try:
            self.assertEqual(ilink.poll_once(session), 0)
        finally:
            ilink.get_updates = real_get_updates
        self.assertTrue(os.path.exists(ilink.HEARTBEAT_FILE))

    def test_4_outbox_send_payload_shape(self):
        session = ilink.load_session()
        with open(os.path.join(ilink.OUTBOX_DIR, "r1.json"), "w") as f:
            json.dump({"text": "你好，我是 Muse"}, f)
        sent = ilink.flush_outbox(session)
        self.assertEqual(sent, 1)
        sends = [c for c in CAPTURED if "sendmessage" in c[0]]
        self.assertTrue(sends)
        _, headers, body = sends[-1]
        msg = body["msg"]
        self.assertEqual(msg["from_user_id"], "")
        self.assertEqual(msg["to_user_id"], "owner@im.wechat")
        self.assertEqual(msg["message_type"], 2)
        self.assertEqual(msg["message_state"], 2)
        self.assertEqual(msg["item_list"],
                         [{"type": 1, "text_item": {"text": "你好，我是 Muse"}}])
        self.assertEqual(msg["context_token"], "ctx-1")  # cached fallback
        self.assertTrue(msg["client_id"].startswith("muse-wechat:"))
        self.assertEqual(headers.get("Authorization"), "Bearer TEST_TOKEN")
        self.assertEqual(headers.get("Authorizationtype"), "ilink_bot_token")
        self.assertEqual(body["base_info"]["bot_agent"],
                         "Muse/1.0 (wechat-ilink-bridge)")
        self.assertEqual(os.listdir(ilink.OUTBOX_DIR), [])

    def _write_tmp_file(self, name, content):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def test_5_file_send_three_steps(self):
        # getuploadurl -> CDN upload -> sendmessage(file_item), with the
        # ciphertext verifiably decrypting to the original file.
        session = ilink.load_session()
        content = b"hello wechat file\n"  # 18 bytes -> 32-byte ciphertext
        path = self._write_tmp_file("report.docx", content)
        before = len(CAPTURED)
        ilink.send_file(session, "owner@im.wechat", path, "ctx-1")
        new = CAPTURED[before:]

        up = [c for c in new if "getuploadurl" in c[0]]
        self.assertEqual(len(up), 1)
        req = up[0][2]
        self.assertEqual(req["media_type"], 3)  # FILE
        self.assertEqual(req["to_user_id"], "owner@im.wechat")
        self.assertEqual(req["rawsize"], 18)
        self.assertEqual(req["rawfilemd5"], hashlib.md5(content).hexdigest())
        self.assertEqual(req["filesize"], 32)  # AES-ECB PKCS7 padded size
        self.assertTrue(req["no_need_thumb"])
        self.assertEqual(len(req["filekey"]), 32)
        self.assertEqual(len(req["aeskey"]), 32)
        int(req["filekey"], 16)
        int(req["aeskey"], 16)

        cdn = [c for c in new if c[0].startswith("/upload")]
        self.assertEqual(len(cdn), 1)
        cdn_path, cdn_headers, ciphertext = cdn[0]
        # Fallback URL built from upload_param + filekey (cdn-url.ts).
        self.assertIn("encrypted_query_param=up-param-1", cdn_path)
        self.assertIn(f"filekey={req['filekey']}", cdn_path)
        self.assertEqual(cdn_headers.get("Content-Type"),
                         "application/octet-stream")
        self.assertEqual(len(ciphertext), 32)
        self.assertEqual(
            ilink._aes_ecb_crypt(ciphertext,
                                 bytes.fromhex(req["aeskey"]), decrypt=True),
            content)

        sends = [c for c in new if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 1)
        msg = sends[0][2]["msg"]
        self.assertEqual(msg["context_token"], "ctx-1")
        self.assertEqual(msg["item_list"], [{
            "type": 4,
            "file_item": {
                "media": {
                    "encrypt_query_param": "dl-param-1",
                    "aes_key": base64.b64encode(
                        req["aeskey"].encode("ascii")).decode(),
                    "encrypt_type": 1,
                },
                "file_name": "report.docx",
                "len": "18",
            },
        }])

    def test_6_outbox_file_with_text_sends_text_first(self):
        session = ilink.load_session()
        path = self._write_tmp_file("notes.txt", b"abc")  # 3 -> 16 bytes
        with open(os.path.join(ilink.OUTBOX_DIR, "f1.json"), "w") as f:
            json.dump({"text": "文件发你了", "file": path}, f)
        before = len(CAPTURED)
        self.assertEqual(ilink.flush_outbox(session), 1)
        new = CAPTURED[before:]
        sends = [c for c in new if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 2)  # text caption, then the file
        self.assertEqual(sends[0][2]["msg"]["item_list"],
                         [{"type": 1, "text_item": {"text": "文件发你了"}}])
        self.assertEqual(sends[1][2]["msg"]["item_list"][0]["type"], 4)
        self.assertEqual(os.listdir(ilink.OUTBOX_DIR), [])
        self.assertIn("out-f1.json", os.listdir(ilink.PROCESSED_DIR))

    def test_7_image_routing_uses_full_url_and_mid_size(self):
        session = ilink.load_session()
        path = self._write_tmp_file("pic.png", b"\x89PNG" + b"x" * 100)
        before = len(CAPTURED)
        ilink.send_file(session, "owner@im.wechat", path, "ctx-1")
        new = CAPTURED[before:]
        up = [c for c in new if "getuploadurl" in c[0]][0][2]
        self.assertEqual(up["media_type"], 1)  # IMAGE
        cdn = [c for c in new if c[0].startswith("/upload")][0]
        self.assertIn("encrypted_query_param=full-param", cdn[0])
        sends = [c for c in new if "sendmessage" in c[0]]
        item = sends[0][2]["msg"]["item_list"][0]
        self.assertEqual(item["type"], 2)
        self.assertEqual(item["image_item"]["mid_size"], 112)  # padded size
        self.assertEqual(item["image_item"]["media"]["encrypt_type"], 1)

    def test_8_outbox_missing_file_stays_put(self):
        session = ilink.load_session()
        with open(os.path.join(ilink.OUTBOX_DIR, "bad.json"), "w") as f:
            json.dump({"text": "x", "file": "/nonexistent/nope.pdf"}, f)
        self.assertEqual(ilink.flush_outbox(session), 0)
        self.assertIn("bad.json", os.listdir(ilink.OUTBOX_DIR))
        os.remove(os.path.join(ilink.OUTBOX_DIR, "bad.json"))

    def test_9_partial_failure_does_not_resend_text(self):
        # Regression: the 2026-12-01 23:00 paper push re-sent its text
        # caption five times because the file part kept failing and the
        # whole outbox entry was retried from scratch.
        session = ilink.load_session()
        path = self._write_tmp_file("doc.txt", b"hello")
        outbox_path = os.path.join(ilink.OUTBOX_DIR, "p1.json")
        with open(outbox_path, "w") as f:
            json.dump({"text": "说明", "file": path}, f)
        real_send_file = ilink.send_file

        def boom(*a, **k):
            raise RuntimeError("connection dropped")

        ilink.send_file = boom
        try:
            before = len(CAPTURED)
            self.assertEqual(ilink.flush_outbox(session), 0)
        finally:
            ilink.send_file = real_send_file
        sends = [c for c in CAPTURED[before:] if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 1)  # only the text went out
        self.assertEqual(sends[0][2]["msg"]["item_list"],
                         [{"type": 1, "text_item": {"text": "说明"}}])
        with open(outbox_path) as f:
            saved = json.load(f)
        self.assertTrue(saved.get("_text_sent"))
        self.assertFalse(saved.get("_file_sent"))
        # Simulate the retry window passing; the retry must send only
        # the file, not the text again.
        saved["_last_attempt"] = 0
        with open(outbox_path, "w") as f:
            json.dump(saved, f)
        before = len(CAPTURED)
        self.assertEqual(ilink.flush_outbox(session), 1)
        sends = [c for c in CAPTURED[before:] if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][2]["msg"]["item_list"][0]["type"], 4)
        self.assertEqual(os.listdir(ilink.OUTBOX_DIR), [])
        self.assertIn("out-p1.json", os.listdir(ilink.PROCESSED_DIR))

    def _write_wav(self, name="tone.wav", seconds=0.25, rate=8000):
        path = os.path.join(self.tmp, name)
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(b"\x00\x00" * int(rate * seconds))
        return path

    def test_9a_inbound_media_downloaded_decrypted_saved(self):
        # One poll carrying an image (raw-bytes aes_key), a file
        # (hex-string aes_key) and a voice (hex-string aes_key, SILK):
        # all three must be downloaded, decrypted and saved, with the
        # inbox JSON pointing at the saved files.
        session = ilink.load_session()
        img_key = bytes(range(16))
        img_plain = b"\xff\xd8\xff" + b"fake-jpeg-body" * 4
        Handler.DOWNLOAD_BLOBS["img-param"] = ilink._aes_ecb_crypt(
            img_plain, img_key)
        file_key = bytes(range(16, 32))
        file_plain = b"%PDF-fake-content"
        Handler.DOWNLOAD_BLOBS["file-param"] = ilink._aes_ecb_crypt(
            file_plain, file_key)
        silk_plain = b"#!SILK_V3" + b"\x00" * 40
        Handler.DOWNLOAD_BLOBS["voice-param"] = ilink._aes_ecb_crypt(
            silk_plain, file_key)
        hex_key_b64 = base64.b64encode(file_key.hex().encode()).decode()
        msgs = [{
            "message_id": 101, "message_type": 1,
            "from_user_id": "owner@im.wechat", "context_token": "ctx-1",
            "item_list": [{"type": 2, "image_item": {"media": {
                "encrypt_query_param": "img-param",
                "aes_key": base64.b64encode(img_key).decode(),
                "encrypt_type": 1}}}],
        }, {
            "message_id": 102, "message_type": 1,
            "from_user_id": "owner@im.wechat", "context_token": "ctx-1",
            "item_list": [{"type": 4, "file_item": {
                "file_name": "doc.pdf",
                "media": {"encrypt_query_param": "file-param",
                          "aes_key": hex_key_b64, "encrypt_type": 1}}}],
        }, {
            "message_id": 103, "message_type": 1,
            "from_user_id": "owner@im.wechat", "context_token": "ctx-1",
            "item_list": [{"type": 3, "voice_item": {
                "text": "语音转文字",
                "media": {"encrypt_query_param": "voice-param",
                          "aes_key": hex_key_b64, "encrypt_type": 1}}}],
        }]
        real_get_updates = ilink.get_updates
        ilink.get_updates = lambda s, c: {
            "ret": 0, "get_updates_buf": "cursor-2", "msgs": msgs}
        try:
            self.assertEqual(ilink.poll_once(session), 3)
        finally:
            ilink.get_updates = real_get_updates
        records = {}
        for n in os.listdir(ilink.INBOX_DIR):
            if n.endswith(".json"):
                with open(os.path.join(ilink.INBOX_DIR, n)) as f:
                    rec = json.load(f)
                records[rec["message_id"]] = (n, rec)
        img_name, img_rec = records["101"]
        self.assertEqual(len(img_rec["media_files"]), 1)
        img_path = img_rec["media_files"][0]
        self.assertTrue(img_path.endswith("-0.jpg"))
        with open(img_path, "rb") as f:
            self.assertEqual(f.read(), img_plain)
        self.assertIn("[image]", img_rec["text"])
        self.assertIn(img_path, img_rec["text"])
        _, file_rec = records["102"]
        self.assertTrue(file_rec["media_files"][0].endswith("-0.pdf"))
        with open(file_rec["media_files"][0], "rb") as f:
            self.assertEqual(f.read(), file_plain)
        _, voice_rec = records["103"]
        self.assertTrue(voice_rec["media_files"][0].endswith("-0.silk"))
        with open(voice_rec["media_files"][0], "rb") as f:
            self.assertEqual(f.read(), silk_plain)
        self.assertIn("语音转文字", voice_rec["text"])
        # Clean up so no other test sees these inbox records.
        for n, _rec in records.values():
            os.remove(os.path.join(ilink.INBOX_DIR, n))

    def test_9b_inbound_media_failure_keeps_message(self):
        # A 404 download must not lose the message or break the poll.
        session = ilink.load_session()
        msgs = [{
            "message_id": 104, "message_type": 1,
            "from_user_id": "owner@im.wechat", "context_token": "ctx-1",
            "item_list": [{"type": 2, "image_item": {"media": {
                "encrypt_query_param": "missing-param",
                "aes_key": base64.b64encode(bytes(16)).decode(),
                "encrypt_type": 1}}}],
        }]
        real_get_updates = ilink.get_updates
        ilink.get_updates = lambda s, c: {
            "ret": 0, "get_updates_buf": "cursor-2", "msgs": msgs}
        try:
            self.assertEqual(ilink.poll_once(session), 1)
        finally:
            ilink.get_updates = real_get_updates
        for n in os.listdir(ilink.INBOX_DIR):
            if n.endswith(".json"):
                with open(os.path.join(ilink.INBOX_DIR, n)) as f:
                    rec = json.load(f)
                if rec["message_id"] == "104":
                    self.assertEqual(rec["media_files"], [])
                    self.assertIn("[image]", rec["text"])
                    os.remove(os.path.join(ilink.INBOX_DIR, n))

    def test_9c_send_image_cli_alias(self):
        path = self._write_tmp_file("photo.jpg", b"\xff\xd8\xff" + b"y" * 50)
        before = len(CAPTURED)
        self.assertEqual(
            ilink.cmd_send_file.__name__, "cmd_send_file")  # alias target
        rc = ilink.main(["ilink.py", "send-image",
                         "owner@im.wechat", path])
        self.assertEqual(rc, 0)
        new = CAPTURED[before:]
        up = [c for c in new if "getuploadurl" in c[0]][0][2]
        self.assertEqual(up["media_type"], 1)  # IMAGE
        sends = [c for c in new if "sendmessage" in c[0]]
        item = sends[0][2]["msg"]["item_list"][0]
        self.assertEqual(item["type"], 2)
        self.assertIn("image_item", item)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "ffmpeg/ffprobe not available")
    def test_9d_send_voice_structure_and_transcode(self):
        # A WAV input is transcoded to MP3 and sent as a voice_item:
        # getuploadurl media_type 4, item type 3, encode_type 7 (mp3),
        # 24 kHz mono, playtime in milliseconds.
        session = ilink.load_session()
        path = self._write_wav()
        before = len(CAPTURED)
        ilink.send_voice(session, "owner@im.wechat", path, "ctx-1")
        new = CAPTURED[before:]
        up = [c for c in new if "getuploadurl" in c[0]]
        self.assertEqual(len(up), 1)
        req = up[0][2]
        self.assertEqual(req["media_type"], 4)  # VOICE
        cdn = [c for c in new if c[0].startswith("/upload")]
        self.assertEqual(len(cdn), 1)
        uploaded_mp3 = ilink._aes_ecb_crypt(
            cdn[0][2], bytes.fromhex(req["aeskey"]), decrypt=True)
        # MP3 frame sync or ID3 tag: proves the payload really is MP3.
        self.assertTrue(uploaded_mp3[:3] == b"ID3"
                        or uploaded_mp3[:2] in (b"\xff\xfb", b"\xff\xf3",
                                                 b"\xff\xf2"))
        sends = [c for c in new if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 1)
        item = sends[0][2]["msg"]["item_list"][0]
        self.assertEqual(item["type"], 3)
        voice = item["voice_item"]
        self.assertEqual(voice["encode_type"], 7)  # mp3
        self.assertEqual(voice["bits_per_sample"], 16)
        self.assertEqual(voice["sample_rate"], 24000)
        self.assertTrue(150 <= voice["playtime"] <= 800)  # ~0.25 s + padding
        self.assertEqual(voice["media"]["encrypt_query_param"], "dl-param-1")
        self.assertEqual(
            voice["media"]["aes_key"],
            base64.b64encode(req["aeskey"].encode("ascii")).decode())
        self.assertEqual(voice["media"]["encrypt_type"], 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "ffmpeg/ffprobe not available")
    def test_9e_outbox_voice_partial_progress(self):
        # Like test_9 for files: when the voice part fails, the retry
        # must not re-send the text that already went out.
        session = ilink.load_session()
        path = self._write_wav("voice2.wav")
        outbox_path = os.path.join(ilink.OUTBOX_DIR, "v1.json")
        with open(outbox_path, "w") as f:
            json.dump({"text": "语音说明", "voice": path}, f)
        real_send_voice = ilink.send_voice

        def boom(*a, **k):
            raise RuntimeError("connection dropped")

        ilink.send_voice = boom
        try:
            before = len(CAPTURED)
            self.assertEqual(ilink.flush_outbox(session), 0)
        finally:
            ilink.send_voice = real_send_voice
        sends = [c for c in CAPTURED[before:] if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 1)  # only the text went out
        with open(outbox_path) as f:
            saved = json.load(f)
        self.assertTrue(saved.get("_text_sent"))
        self.assertFalse(saved.get("_voice_sent"))
        saved["_last_attempt"] = 0
        with open(outbox_path, "w") as f:
            json.dump(saved, f)
        before = len(CAPTURED)
        self.assertEqual(ilink.flush_outbox(session), 1)
        sends = [c for c in CAPTURED[before:] if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][2]["msg"]["item_list"][0]["type"], 3)
        self.assertEqual(os.listdir(ilink.OUTBOX_DIR), [])
        self.assertIn("out-v1.json", os.listdir(ilink.PROCESSED_DIR))


    def test_9f_identical_outbox_entries_send_once(self):
        # Regression (2026-12-02): one push was written as two outbox
        # files (UTC vs local timestamp names) and both were sent. The
        # sent-ledger dedup must deliver the content exactly once and
        # file the second entry away as deduped.
        session = ilink.load_session()
        for name in ("dup-a.json", "dup-b.json"):
            with open(os.path.join(ilink.OUTBOX_DIR, name), "w") as f:
                json.dump({"to_user_id": "owner@im.wechat",
                           "text": "去重测试"}, f)
        before = len(CAPTURED)
        self.assertEqual(ilink.flush_outbox(session), 2)
        sends = [c for c in CAPTURED[before:] if "sendmessage" in c[0]]
        self.assertEqual(len(sends), 1)
        self.assertEqual(os.listdir(ilink.OUTBOX_DIR), [])
        with open(os.path.join(ilink.PROCESSED_DIR,
                               "out-dup-a.json")) as f:
            a = json.load(f)
        with open(os.path.join(ilink.PROCESSED_DIR,
                               "out-dup-b.json")) as f:
            b = json.load(f)
        self.assertNotIn("_deduped", a)
        self.assertTrue(b.get("_deduped"))
        self.assertTrue(os.path.exists(ilink.SENT_LEDGER_FILE))


if __name__ == "__main__":
    unittest.main(verbosity=2)
