#!/usr/bin/env python3
"""Minimal WeChat iLink bridge for Muse — written from Tencent's official
@tencent-weixin/openclaw-weixin protocol (v2.4.10, MIT, Tencent).

Design:
- Python standard library only for all network/protocol work. The single
  vendored dependency is `qrcode` (in ./vendor) used solely to render the
  login QR code as a PNG.
- All API traffic goes to Tencent's official gateway
  https://ilinkai.weixin.qq.com via this machine's standard outbound
  HTTPS route — no third-party API servers, no inbound ports.
- The login token is stored only in state/session.json with mode 0600 and
  is never printed.
- Incoming messages land as JSON files in inbox/; replies are JSON files
  in outbox/. Nothing else in Muse needs to know the protocol.

Protocol notes (verified against the official package source):
- QR login: POST ilink/bot/get_bot_qrcode?bot_type=3  {"local_token_list": []}
  -> {qrcode, qrcode_img_content}
  Poll: GET ilink/bot/get_qrcode_status?qrcode=... (long poll, ~35s)
  statuses: wait / scaned / confirmed / expired / scaned_but_redirect /
            need_verifycode / verify_code_blocked / binded_redirect
  confirmed -> {bot_token, ilink_bot_id, ilink_user_id, baseurl}
- Receive: POST ilink/bot/getupdates {"get_updates_buf": <cursor>, base_info}
  -> {msgs, get_updates_buf, ret/errcode}  (errcode -14 = session expired)
- Send: POST ilink/bot/sendmessage {"msg": {...}, base_info}
  msg: from_user_id "", to_user_id, unique client_id, message_type 2 (BOT),
       message_state 2 (FINISH), item_list [{type 1, text_item {text}}],
       context_token from the incoming message being replied to.
  One item per sendmessage request; a text caption is a separate request
  sent before the media item.
- File/image/video send (upload.ts / cdn-upload.ts / send.ts):
  1. read file; rawsize = plaintext bytes; rawfilemd5 = MD5 hex of
     plaintext; filesize = AES-ECB PKCS7 padded size =
     ceil((rawsize + 1) / 16) * 16; filekey = random 16 bytes hex;
     aeskey = random 16 bytes (hex-encoded when sent to the gateway).
  2. POST ilink/bot/getuploadurl {filekey, media_type (1 image / 2 video /
     3 file), to_user_id, rawsize, rawfilemd5, filesize,
     no_need_thumb: true, aeskey, base_info}
     -> {upload_param, thumb_upload_param, upload_full_url}
  3. AES-128-ECB encrypt the plaintext with aeskey (PKCS7 padding);
     POST the ciphertext as application/octet-stream to upload_full_url
     when present, else
     {cdn_base}/upload?encrypted_query_param=<upload_param>
     &filekey=<filekey>  (cdn_base default
     https://novac2c.cdn.weixin.qq.com/c2c); up to 3 attempts on server
     errors, 4xx aborts immediately. The download reference is the
     response header x-encrypted-param.
  4. sendmessage with the media item:
     file:   {type 4, file_item: {media: {encrypt_query_param,
             aes_key: base64 of the aeskey *hex string* bytes,
             encrypt_type: 1}, file_name, len: str(rawsize)}}
     image:  {type 2, image_item: {media: {...}, mid_size: filesize}}
     video:  {type 5, video_item: {media: {...}, video_size: filesize}}
  The AES key is generated locally per file (never derived from the
  session token); encryption uses the `openssl` CLI (no new Python
  dependency) via `openssl enc -aes-128-ecb -K <hexkey>`.
- Media download (pic-decrypt.ts / cdn-url.ts / media-download.ts):
  GET media.full_url when present, else
  {cdn_base}/download?encrypted_query_param=<param>; the body is the
  AES-128-ECB ciphertext. CDNMedia.aes_key parsing is encoding-tolerant:
  base64 -> 16 raw bytes is the key itself (images); base64 -> 32 ASCII
  hex chars means parse the hex (file / voice / video). An image item's
  own `aeskey` field (hex string) wins over media.aes_key when present.
  An image with no key at all is stored unencrypted (plain download).
  Received voice is SILK (encode_type 6, 24 kHz); it is stored raw —
  no SILK decoder exists in this environment.
- Voice send: the official package never sends voice, but the proto
  (api/types.ts) defines it: upload with media_type 4, then sendmessage
  {type 3, voice_item: {media, encode_type, bits_per_sample,
  sample_rate, playtime (ms)}}. encode_type: 1 pcm / 4 speex / 5 amr /
  6 silk / 7 mp3 / 8 ogg-speex. ffmpeg here has no SILK encoder, so
  non-SILK input is transcoded to mono 24 kHz MP3 (encode_type 7) with
  ffmpeg and the duration is probed with ffprobe; a .silk input is
  uploaded as-is (encode_type 6).
- Headers: iLink-App-Id "bot", iLink-App-ClientVersion as uint32
  (major<<16 | minor<<8 | patch of the official channel version),
  AuthorizationType: ilink_bot_token, X-WECHAT-UIN = base64 of a random
  uint32 decimal string, Authorization: Bearer <bot_token> when logged in.
"""

import base64
import hashlib
import http.client
import json
import mimetypes
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BRIDGE_HOME = os.environ.get(
    "WECHAT_BRIDGE_HOME", os.path.dirname(os.path.abspath(__file__))
)
STATE_DIR = os.path.join(BRIDGE_HOME, "state")
INBOX_DIR = os.path.join(BRIDGE_HOME, "inbox")
OUTBOX_DIR = os.path.join(BRIDGE_HOME, "outbox")
PROCESSED_DIR = os.path.join(BRIDGE_HOME, "processed")
INBOX_MEDIA_DIR = os.path.join(BRIDGE_HOME, "inbox_media")

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
# Weixin CDN base for media uploads (official default; override with
# ILINK_CDN_BASE_URL if a session ever carries a different one).
CDN_BASE_URL = os.environ.get(
    "ILINK_CDN_BASE_URL", "https://novac2c.cdn.weixin.qq.com/c2c")
MEDIA_TYPE_IMAGE = 1
MEDIA_TYPE_VIDEO = 2
MEDIA_TYPE_FILE = 3
MEDIA_TYPE_VOICE = 4
# Official cap for one downloaded media file (media-download.ts).
INBOUND_MEDIA_MAX_BYTES = 100 * 1024 * 1024
# VoiceItem.encode_type values (api/types.ts).
VOICE_ENCODE_SILK = 6
VOICE_ENCODE_MP3 = 7
VOICE_SAMPLE_RATE = 24000  # official default for Weixin voice
CDN_UPLOAD_MAX_RETRIES = 3
OUTBOX_RETRY_SECS = 45  # min seconds between retries of one outbox reply
SENT_LEDGER_FILE = os.path.join(STATE_DIR, "sent_ledger.json")
DEDUP_WINDOW_SECS = 600  # identical outbox entries completed within
# this window are treated as duplicates of each other and not re-sent
FIXED_LOGIN_BASE_URL = os.environ.get("ILINK_BASE_URL", DEFAULT_BASE_URL)
CHANNEL_VERSION = "2.4.10"  # official @tencent-weixin/openclaw-weixin version
BOT_AGENT = "Muse/1.0 (wechat-ilink-bridge)"
ILINK_APP_ID = "bot"
BOT_TYPE = "3"

SESSION_FILE = os.path.join(STATE_DIR, "session.json")
PENDING_LOGIN_FILE = os.path.join(STATE_DIR, "pending_login.json")
CURSOR_FILE = os.path.join(STATE_DIR, "cursor.txt")
# Touched on every poll attempt (success or benign disconnect). The
# watchdog uses its mtime to tell "the poll loop is alive and trying"
# apart from "a poll actually succeeded" (cursor mtime), so a stretch
# of server-closed long-polls is not mistaken for a dead bridge.
HEARTBEAT_FILE = os.path.join(STATE_DIR, "last_poll.txt")
CONTEXT_FILE = os.path.join(STATE_DIR, "context.json")
EXPIRED_FLAG = os.path.join(STATE_DIR, "session_expired")

# Use the environment's standard outbound HTTPS route (urllib honours the
# usual proxy env vars). Verified 2026-11-30: the official gateway answers
# correctly through this VM's egress; a forced direct connection fails the
# TLS handshake here. Never hardcode any proxy address or credential.
_OPENER = urllib.request.build_opener()


def _client_version() -> int:
    major, minor, patch = (int(p) for p in CHANNEL_VERSION.split("."))
    return ((major & 0xFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF)


def _base_info() -> dict:
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def _common_headers() -> dict:
    return {
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": str(_client_version()),
    }


def _post_headers(token: str | None) -> dict:
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": base64.b64encode(
            str(secrets.randbits(32)).encode()
        ).decode(),
        **_common_headers(),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _request_json(method: str, base_url: str, endpoint: str,
                  body: dict | None, token: str | None,
                  timeout: float) -> dict:
    url = base_url.rstrip("/") + "/" + endpoint
    data = json.dumps(body).encode() if body is not None else None
    headers = _post_headers(token) if method == "POST" else _common_headers()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


class SessionExpired(Exception):
    pass


# The gateway routinely closes the 40s long-poll without a response
# ("Remote end closed connection without response"). That is server-side
# behaviour, not a bridge failure: treat it exactly like an empty poll —
# reconnect quietly instead of logging an error. RemoteDisconnected
# arrives either bare (http.client.HTTPException) or wrapped in a
# URLError, so both are covered, along with plain resets/timeouts.
BENIGN_POLL_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    ConnectionError,
    TimeoutError,
)


# ---------------------------------------------------------------- session ---

def _ensure_dirs() -> None:
    for d in (STATE_DIR, INBOX_DIR, OUTBOX_DIR, PROCESSED_DIR,
              INBOX_MEDIA_DIR):
        os.makedirs(d, exist_ok=True)


def save_session(session: dict) -> None:
    _ensure_dirs()
    tmp = SESSION_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(session, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SESSION_FILE)


def load_session() -> dict | None:
    try:
        with open(SESSION_FILE) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _save_context(user_id: str, context_token: str) -> None:
    _ensure_dirs()
    ctx = {}
    try:
        with open(CONTEXT_FILE) as f:
            ctx = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass
    ctx[user_id] = context_token
    tmp = CONTEXT_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ctx, f)
    os.replace(tmp, CONTEXT_FILE)


def _load_context(user_id: str) -> str | None:
    try:
        with open(CONTEXT_FILE) as f:
            return json.load(f).get(user_id)
    except (OSError, json.JSONDecodeError):
        return None


# ------------------------------------------------------------------ login ---

def fetch_qrcode(base_url: str | None = None) -> dict:
    base_url = base_url or FIXED_LOGIN_BASE_URL
    return _request_json(
        "POST", base_url, f"ilink/bot/get_bot_qrcode?bot_type={BOT_TYPE}",
        {"local_token_list": []}, None, timeout=30,
    )


def poll_qrcode_status(base_url: str, qrcode: str,
                       verify_code: str | None = None) -> dict:
    endpoint = f"ilink/bot/get_qrcode_status?qrcode={qrcode}"
    if verify_code:
        endpoint += f"&verify_code={verify_code}"
    try:
        return _request_json("GET", base_url, endpoint, None, None, timeout=40)
    except Exception:
        # Long-poll timeouts / transient gateway errors mean "keep waiting",
        # mirroring the official client.
        return {"status": "wait"}


def render_qrcode_png(content: str, path: str) -> bool:
    vendor = os.path.join(BRIDGE_HOME, "vendor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    try:
        import qrcode  # vendored, used only to draw the QR image

        img = qrcode.make(content)
        img.save(path)
        return True
    except Exception as exc:  # pragma: no cover - depends on local libs
        print(f"warning: could not render QR png: {exc}", file=sys.stderr)
        return False


def cmd_login() -> int:
    _ensure_dirs()
    qr = fetch_qrcode()
    qrcode_id = qr.get("qrcode")
    qrcode_url = qr.get("qrcode_img_content")
    if not qrcode_id or not qrcode_url:
        print("error: unexpected QR response from gateway", file=sys.stderr)
        return 1
    pending = {"qrcode": qrcode_id, "qrcode_url": qrcode_url,
               "started_at": time.time()}
    with open(PENDING_LOGIN_FILE, "w") as f:
        json.dump(pending, f)
    # Unique filename per QR: chat clients cache attachments by path, and a
    # re-issued QR saved over the same file can display the stale (invalid)
    # code. Each fetch/refresh gets its own file.
    png_path = os.path.join(STATE_DIR, f"qrcode-{int(time.time())}.png")
    render_qrcode_png(qrcode_url, png_path)
    print(f"QRCODE_URL {qrcode_url}")
    print(f"QRCODE_PNG {png_path}")
    print("Waiting for scan (up to 8 minutes)...", flush=True)

    base_url = FIXED_LOGIN_BASE_URL
    deadline = time.time() + 8 * 60
    refreshes = 0
    verify_code = None
    scanned = False
    while time.time() < deadline:
        status = poll_qrcode_status(base_url, qrcode_id, verify_code)
        state = status.get("status")
        if state == "wait":
            continue
        if state == "scaned":
            if not scanned:
                print("Scanned, verifying...", flush=True)
                scanned = True
            verify_code = None
            continue
        if state == "scaned_but_redirect" and status.get("redirect_host"):
            base_url = f"https://{status['redirect_host']}"
            continue
        if state == "need_verifycode":
            code = os.environ.get("WECHAT_VERIFY_CODE") or input(
                "Enter the number shown in WeChat: ").strip()
            verify_code = code
            continue
        if state in ("expired", "verify_code_blocked"):
            refreshes += 1
            if refreshes > 3:
                print("error: QR expired too many times", file=sys.stderr)
                return 1
            print("QR expired, refreshing...", flush=True)
            qr = fetch_qrcode()
            qrcode_id, qrcode_url = qr.get("qrcode"), qr.get("qrcode_img_content")
            with open(PENDING_LOGIN_FILE, "w") as f:
                json.dump({"qrcode": qrcode_id, "qrcode_url": qrcode_url,
                           "started_at": time.time()}, f)
            png_path = os.path.join(STATE_DIR, f"qrcode-{int(time.time())}.png")
            render_qrcode_png(qrcode_url, png_path)
            print(f"QRCODE_URL {qrcode_url}")
            print(f"QRCODE_PNG {png_path}", flush=True)
            scanned = False
            continue
        if state == "binded_redirect":
            print("This bot is already bound; existing session stays valid.")
            return 0
        if state == "confirmed":
            if not status.get("ilink_bot_id"):
                print("error: confirmed but no ilink_bot_id", file=sys.stderr)
                return 1
            save_session({
                "bot_token": status.get("bot_token"),
                "ilink_bot_id": status.get("ilink_bot_id"),
                "ilink_user_id": status.get("ilink_user_id"),
                "baseurl": status.get("baseurl") or DEFAULT_BASE_URL,
                "saved_at": time.time(),
            })
            if os.path.exists(EXPIRED_FLAG):
                os.remove(EXPIRED_FLAG)
            print("LOGIN_OK login saved (token stored locally, mode 0600)")
            return 0
        time.sleep(1)
    print("error: login timed out", file=sys.stderr)
    return 1


# -------------------------------------------------------------- messaging ---

def get_updates(session: dict, cursor: str) -> dict:
    base_url = session.get("baseurl") or DEFAULT_BASE_URL
    if os.environ.get("ILINK_BASE_URL"):
        base_url = os.environ["ILINK_BASE_URL"]
    resp = _request_json(
        "POST", base_url, "ilink/bot/getupdates",
        {"get_updates_buf": cursor, "base_info": _base_info()},
        session.get("bot_token"), timeout=40,
    )
    if resp.get("errcode") == -14 or resp.get("ret") == -14:
        raise SessionExpired(resp.get("errmsg") or "session expired")
    return resp


def _api_base_url(session: dict) -> str:
    base_url = session.get("baseurl") or DEFAULT_BASE_URL
    if os.environ.get("ILINK_BASE_URL"):
        base_url = os.environ["ILINK_BASE_URL"]
    return base_url


def _send_msg(session: dict, to_user_id: str, item: dict,
              context_token: str | None = None) -> dict:
    """One sendmessage request carrying exactly one item_list entry."""
    client_id = f"muse-wechat:{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    msg = {
        "from_user_id": "",
        "to_user_id": to_user_id,
        "client_id": client_id,
        "message_type": 2,   # BOT
        "message_state": 2,  # FINISH
        "item_list": [item],
    }
    if context_token:
        msg["context_token"] = context_token
    resp = _request_json(
        "POST", _api_base_url(session), "ilink/bot/sendmessage",
        {"msg": msg, "base_info": _base_info()},
        session.get("bot_token"), timeout=20,
    )
    if resp.get("ret") not in (None, 0):
        raise RuntimeError(f"sendmessage ret={resp.get('ret')} "
                           f"errmsg={resp.get('errmsg')}")
    return resp


def send_text(session: dict, to_user_id: str, text: str,
              context_token: str | None = None) -> dict:
    return _send_msg(session, to_user_id,
                     {"type": 1, "text_item": {"text": text}}, context_token)


# ------------------------------------------------------------ file send ---

def _aes_ecb_padded_size(plaintext_size: int) -> int:
    """AES-128-ECB ciphertext size with PKCS7 padding (official formula)."""
    return ((plaintext_size + 1 + 15) // 16) * 16


def _aes_ecb_crypt(plaintext: bytes, key: bytes, decrypt: bool = False) -> bytes:
    """AES-128-ECB via the `openssl` CLI (PKCS7 padding, no salt).

    No cryptography/PyCryptodome package is installed in this environment
    and none is installed for this; `openssl enc -aes-128-ecb -K <hex>`
    is the stdlib-free equivalent of the official Node createCipheriv
    call. `decrypt` exists for the mock-server tests (round-trip check).
    """
    cmd = ["openssl", "enc", "-aes-128-ecb", "-K", key.hex()]
    if decrypt:
        cmd.append("-d")
    proc = subprocess.run(cmd, input=plaintext, capture_output=True,
                          timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(
            f"openssl aes-128-ecb failed: "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def _media_type_for(file_path: str) -> int:
    mime, _ = mimetypes.guess_type(file_path)
    if mime:
        if mime.startswith("video/"):
            return MEDIA_TYPE_VIDEO
        if mime.startswith("image/"):
            return MEDIA_TYPE_IMAGE
    return MEDIA_TYPE_FILE


def get_upload_url(session: dict, filekey: str, media_type: int,
                   to_user_id: str, rawsize: int, rawfilemd5: str,
                   filesize: int, aeskey_hex: str) -> dict:
    resp = _request_json(
        "POST", _api_base_url(session), "ilink/bot/getuploadurl",
        {
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "no_need_thumb": True,
            "aeskey": aeskey_hex,
            "base_info": _base_info(),
        },
        session.get("bot_token"), timeout=15,
    )
    if resp.get("ret") not in (None, 0):
        raise RuntimeError(f"getuploadurl ret={resp.get('ret')} "
                           f"errmsg={resp.get('errmsg')}")
    return resp


def _cdn_upload_url(upload_full_url: str | None, upload_param: str | None,
                    filekey: str) -> str:
    """upload_full_url from the gateway wins; otherwise build the CDN URL
    exactly as the official client does (cdn-url.ts)."""
    full = (upload_full_url or "").strip()
    if full:
        return full
    if not upload_param:
        raise RuntimeError(
            "getuploadurl returned no upload URL (need upload_full_url "
            "or upload_param)")
    return (f"{CDN_BASE_URL}/upload?encrypted_query_param="
            f"{urllib.parse.quote(upload_param)}"
            f"&filekey={urllib.parse.quote(filekey)}")


def _post_octet_stream(url: str, body: bytes) -> str:
    """POST ciphertext to the CDN; returns the x-encrypted-param header.

    Retries up to CDN_UPLOAD_MAX_RETRIES on server (5xx) / network
    errors; a 4xx response aborts immediately, mirroring the official
    client. No auth headers — the CDN request carries only the
    Content-Type header (cdn-upload.ts).
    """
    last_exc: Exception | None = None
    for attempt in range(1, CDN_UPLOAD_MAX_RETRIES + 1):
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/octet-stream"})
        try:
            with _OPENER.open(req, timeout=30) as resp:
                param = resp.headers.get("x-encrypted-param")
            if not param:
                raise RuntimeError(
                    "CDN upload response missing x-encrypted-param header")
            return param
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500:
                raise RuntimeError(
                    f"CDN upload client error {exc.code}: "
                    f"{exc.headers.get('x-error-message') or exc}") from exc
            last_exc = exc
        except (urllib.error.URLError, http.client.HTTPException,
                ConnectionError, TimeoutError) as exc:
            last_exc = exc
        if attempt < CDN_UPLOAD_MAX_RETRIES:
            time.sleep(1)
    raise RuntimeError(
        f"CDN upload failed after {CDN_UPLOAD_MAX_RETRIES} attempts: "
        f"{last_exc}")


def upload_file_to_cdn(session: dict, file_path: str,
                       to_user_id: str,
                       media_type: int | None = None) -> dict:
    """Official upload pipeline: read -> hash -> getuploadurl -> encrypt
    -> CDN upload. Returns filekey, download param, aeskey (hex),
    plaintext/ciphertext sizes and the media type. `media_type` forces
    the getuploadurl media type (voice uploads pass MEDIA_TYPE_VOICE:
    an .mp3 would otherwise be classified as a plain file)."""
    with open(file_path, "rb") as f:
        plaintext = f.read()
    rawsize = len(plaintext)
    rawfilemd5 = hashlib.md5(plaintext).hexdigest()
    filesize = _aes_ecb_padded_size(rawsize)
    filekey = secrets.token_hex(16)
    aeskey = secrets.token_bytes(16)
    if media_type is None:
        media_type = _media_type_for(file_path)
    resp = get_upload_url(session, filekey, media_type, to_user_id,
                          rawsize, rawfilemd5, filesize, aeskey.hex())
    ciphertext = _aes_ecb_crypt(plaintext, aeskey)
    if len(ciphertext) != filesize:
        raise RuntimeError(
            f"ciphertext size {len(ciphertext)} != expected {filesize}")
    url = _cdn_upload_url(resp.get("upload_full_url"),
                          resp.get("upload_param"), filekey)
    download_param = _post_octet_stream(url, ciphertext)
    return {
        "filekey": filekey,
        "download_param": download_param,
        "aeskey_hex": aeskey.hex(),
        "file_size": rawsize,
        "file_size_ciphertext": filesize,
        "media_type": media_type,
    }


def _media_ref(uploaded: dict) -> dict:
    """The CDNMedia reference for one uploaded file.

    Note the official quirk: media.aes_key is the base64 encoding of the
    aeskey *hex string* bytes (Buffer.from(hexString).toString("base64")),
    not of the raw 16 key bytes.
    """
    return {
        "encrypt_query_param": uploaded["download_param"],
        "aes_key": base64.b64encode(
            uploaded["aeskey_hex"].encode("ascii")).decode(),
        "encrypt_type": 1,
    }


def _media_item(uploaded: dict, file_name: str) -> dict:
    """The sendmessage media item for one uploaded file."""
    media = _media_ref(uploaded)
    if uploaded["media_type"] == MEDIA_TYPE_IMAGE:
        return {"type": 2,
                "image_item": {"media": media,
                               "mid_size": uploaded["file_size_ciphertext"]}}
    if uploaded["media_type"] == MEDIA_TYPE_VIDEO:
        return {"type": 5,
                "video_item": {"media": media,
                               "video_size": uploaded["file_size_ciphertext"]}}
    return {"type": 4,
            "file_item": {"media": media, "file_name": file_name,
                          "len": str(uploaded["file_size"])}}


def send_file(session: dict, to_user_id: str, file_path: str,
              context_token: str | None = None,
              text: str | None = None) -> dict:
    """Upload a local file and send it. Mirrors the official client: a
    text caption, if given, is sent as its own TEXT message first, then
    the media item as a second sendmessage request."""
    if text:
        send_text(session, to_user_id, text, context_token)
    uploaded = upload_file_to_cdn(session, file_path, to_user_id)
    item = _media_item(uploaded, os.path.basename(file_path))
    return _send_msg(session, to_user_id, item, context_token)


# ------------------------------------------------------------ voice send ---

def _probe_audio(file_path: str) -> tuple[int, int]:
    """(duration_ms, sample_rate) via ffprobe; (0, 0) when unknown."""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=sample_rate:format=duration",
             "-of", "json", file_path],
            capture_output=True, timeout=30)
        info = json.loads(proc.stdout.decode("utf-8", "replace"))
        duration_ms = int(float(info["format"]["duration"]) * 1000)
        sample_rate = int(info["streams"][0]["sample_rate"])
        return duration_ms, sample_rate
    except Exception:
        return 0, 0


def _prepare_voice_file(audio_path: str) -> tuple[str, int, int, int, bool]:
    """Normalize an audio file for a voice_item.

    Returns (path_to_upload, encode_type, sample_rate, playtime_ms,
    is_temporary). A .silk file is uploaded as-is (encode_type 6,
    official 24 kHz default; ffprobe cannot read SILK here, so its
    playtime stays 0 = unknown). An .mp3 is uploaded as-is
    (encode_type 7). Anything else is transcoded with ffmpeg to mono
    24 kHz MP3 — this environment's ffmpeg has libmp3lame but no SILK
    encoder — into a temporary file the caller must delete.
    """
    ext = os.path.splitext(audio_path)[1].lower()
    if ext == ".silk":
        return audio_path, VOICE_ENCODE_SILK, VOICE_SAMPLE_RATE, 0, False
    if ext == ".mp3":
        playtime, rate = _probe_audio(audio_path)
        return (audio_path, VOICE_ENCODE_MP3,
                rate or VOICE_SAMPLE_RATE, playtime, False)
    fd, tmp_path = tempfile.mkstemp(suffix=".mp3", prefix="voice-")
    os.close(fd)
    proc = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", audio_path,
         "-ac", "1", "-ar", str(VOICE_SAMPLE_RATE),
         "-codec:a", "libmp3lame", "-b:a", "32k", tmp_path],
        capture_output=True, timeout=120)
    if proc.returncode != 0:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise RuntimeError(
            f"ffmpeg voice transcode failed: "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}")
    playtime, rate = _probe_audio(tmp_path)
    return (tmp_path, VOICE_ENCODE_MP3,
            rate or VOICE_SAMPLE_RATE, playtime, True)


def send_voice(session: dict, to_user_id: str, audio_path: str,
               context_token: str | None = None,
               text: str | None = None) -> dict:
    """Upload an audio file and send it as a voice message.

    The official package defines the voice proto but never sends voice;
    the item below follows api/types.ts VoiceItem: media ref plus
    encode_type, bits_per_sample (16), sample_rate (Hz) and playtime
    (milliseconds). The upload uses getuploadurl media_type 4 (VOICE).
    A text caption, if given, is sent first as its own message, exactly
    like send_file.
    """
    if text:
        send_text(session, to_user_id, text, context_token)
    upload_path, encode_type, sample_rate, playtime, is_tmp = \
        _prepare_voice_file(audio_path)
    try:
        uploaded = upload_file_to_cdn(session, upload_path, to_user_id,
                                      media_type=MEDIA_TYPE_VOICE)
    finally:
        if is_tmp:
            try:
                os.remove(upload_path)
            except OSError:
                pass
    item = {
        "type": 3,
        "voice_item": {
            "media": _media_ref(uploaded),
            "encode_type": encode_type,
            "bits_per_sample": 16,
            "sample_rate": sample_rate,
            "playtime": playtime,
        },
    }
    return _send_msg(session, to_user_id, item, context_token)


def _extract_text(msg: dict) -> str:
    parts = []
    for item in msg.get("item_list") or []:
        itype = item.get("type")
        if itype == 1:
            parts.append((item.get("text_item") or {}).get("text", ""))
        elif itype == 3:
            voice_text = (item.get("voice_item") or {}).get("text")
            parts.append(voice_text or "[voice message]")
        elif itype == 2:
            parts.append("[image]")
        elif itype == 4:
            name = (item.get("file_item") or {}).get("file_name", "file")
            parts.append(f"[file: {name}]")
        elif itype == 5:
            parts.append("[video]")
    return "\n".join(p for p in parts if p)


# --------------------------------------------------------- media receive ---

def _parse_inbound_aes_key(aes_key_b64: str) -> bytes:
    """Parse a received CDNMedia.aes_key (pic-decrypt.ts parseAesKey).

    Two encodings exist in the wild: base64 of the raw 16 key bytes
    (images), and base64 of the 32-char hex string of the key
    (file / voice / video) — the second form must be hex-parsed after
    base64-decoding to recover the actual key.
    """
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        try:
            hex_text = decoded.decode("ascii")
            key = bytes.fromhex(hex_text)
        except (UnicodeDecodeError, ValueError):
            key = b""
        if len(key) == 16:
            return key
    raise ValueError(
        f"aes_key must decode to 16 raw bytes or a 32-char hex string, "
        f"got {len(decoded)} bytes")


def _cdn_download_url(encrypt_query_param: str,
                      full_url: str | None = None) -> str:
    """media.full_url wins; otherwise build the download URL exactly as
    the official client does (cdn-url.ts, fallback enabled upstream)."""
    full = (full_url or "").strip()
    if full:
        return full
    if not encrypt_query_param:
        raise ValueError("media has neither full_url nor encrypt_query_param")
    return (f"{CDN_BASE_URL}/download?encrypted_query_param="
            f"{urllib.parse.quote(encrypt_query_param)}")


def _fetch_cdn_bytes(url: str) -> bytes:
    """Plain GET of CDN bytes (no auth headers, like the official fetch)."""
    req = urllib.request.Request(url, method="GET")
    with _OPENER.open(req, timeout=30) as resp:
        data = resp.read(INBOUND_MEDIA_MAX_BYTES + 1)
    if len(data) > INBOUND_MEDIA_MAX_BYTES:
        raise RuntimeError("inbound media exceeds the 100 MB cap")
    return data


def _sniff_image_ext(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    return ".jpg"  # task default when the format is unclear


def _download_item_media(message_id: str, index: int, item: dict) -> str | None:
    """Download + decrypt one inbound media item into INBOX_MEDIA_DIR.

    Mirrors media-download.ts: image (type 2), voice (type 3, stored as
    raw SILK), file (type 4, keeps the sender's file name extension) and
    video (type 5, .mp4). Returns the saved absolute path, or None for
    non-media items / items without a media reference. Raises on
    download or decrypt failure; the caller logs and carries on.
    """
    itype = item.get("type")
    sub_key = {2: "image_item", 3: "voice_item",
               4: "file_item", 5: "video_item"}.get(itype)
    if not sub_key:
        return None
    sub = item.get(sub_key) or {}
    media = sub.get("media") or {}
    if not media.get("encrypt_query_param") and not media.get("full_url"):
        return None
    _ensure_dirs()
    url = _cdn_download_url(media.get("encrypt_query_param") or "",
                            media.get("full_url"))
    # Key sources, in the official order: an image item's own `aeskey`
    # hex field wins; otherwise CDNMedia.aes_key (either encoding).
    key = None
    if itype == 2 and sub.get("aeskey"):
        key = bytes.fromhex(sub["aeskey"])
    elif media.get("aes_key"):
        key = _parse_inbound_aes_key(media["aes_key"])
    # The CDN drops connections often enough that a single attempt
    # loses media outright — and a silently truncated body only shows
    # up as a decrypt failure — so fetch + validate + decrypt are all
    # inside the retry loop.
    data = None
    last_exc = None
    for _attempt in range(3):
        try:
            raw = _fetch_cdn_bytes(url)
            if key and len(raw) % 16:
                raise ValueError("truncated ciphertext")
            data = _aes_ecb_crypt(raw, key, decrypt=True) if key else raw
            break
        except Exception as exc:  # noqa: BLE001 - retried below
            last_exc = exc
            data = None
            time.sleep(2)
    if data is None:
        raise last_exc
    if itype == 2:
        ext = _sniff_image_ext(data)
    elif itype == 3:
        ext = ".silk"
    elif itype == 4:
        ext = os.path.splitext(sub.get("file_name") or "")[1].lower() or ".bin"
    else:
        ext = ".mp4"
    safe_id = "".join(c for c in str(message_id) if c.isalnum() or c in "-_")
    path = os.path.join(INBOX_MEDIA_DIR, f"{safe_id or 'msg'}-{index}{ext}")
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return path


def _touch_heartbeat() -> None:
    try:
        with open(HEARTBEAT_FILE, "w") as f:
            f.write(str(time.time()))
    except OSError:
        pass


def poll_once(session: dict) -> int:
    """One long-poll round. Returns number of inbox files written.

    A benign disconnect (gateway closed the long-poll without a
    response) is a normal outcome: 0 messages, no error logged.
    """
    _ensure_dirs()
    _touch_heartbeat()
    cursor = ""
    try:
        with open(CURSOR_FILE) as f:
            cursor = f.read().strip()
    except OSError:
        pass
    try:
        resp = get_updates(session, cursor)
    except BENIGN_POLL_ERRORS:
        return 0
    new_cursor = resp.get("get_updates_buf")
    if new_cursor is not None:
        tmp = CURSOR_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(new_cursor)
        os.replace(tmp, CURSOR_FILE)
    owner = session.get("ilink_user_id")
    written = 0
    for msg in resp.get("msgs") or []:
        if msg.get("message_type") != 1:  # only USER messages
            continue
        sender = msg.get("from_user_id")
        if owner and sender != owner:
            continue  # only the account that scanned (the owner) is served
        if msg.get("context_token") and sender:
            _save_context(sender, msg["context_token"])
        message_id = str(msg.get("message_id") or "")
        # Download any media items (image / voice / file / video) to
        # inbox_media/. A failed download is logged and the message is
        # still recorded — media must never break polling.
        media_files = []
        for idx, item in enumerate(msg.get("item_list") or []):
            try:
                saved = _download_item_media(message_id, idx, item)
            except Exception as exc:
                print(f"media download failed for msg {message_id} "
                      f"item {idx}: {exc}", file=sys.stderr)
                saved = None
            if saved:
                media_files.append(saved)
        text = _extract_text(msg)
        for saved in media_files:
            text += f"\n[media file: {saved}]"
        record = {
            "message_id": message_id,
            "from_user_id": sender,
            "text": text,
            "context_token": msg.get("context_token"),
            "create_time_ms": msg.get("create_time_ms"),
            "received_at": time.time(),
            "raw_item_types": [i.get("type") for i in msg.get("item_list") or []],
            "media_files": media_files,
            "raw_items": msg.get("item_list") or [],
        }
        name = f"{int(time.time() * 1000)}-{record['message_id'] or secrets.token_hex(4)}.json"
        tmp = os.path.join(INBOX_DIR, name + ".tmp")
        with open(tmp, "w") as f:
            json.dump(record, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(INBOX_DIR, name))
        written += 1
    return written


def _resolve_outbox_file(file_path: str) -> str:
    """A "file" value in an outbox JSON may be absolute, or relative to
    the bridge home (e.g. "files/report.docx")."""
    if os.path.isabs(file_path):
        return file_path
    return os.path.join(BRIDGE_HOME, file_path)


def _save_outbox_reply(path: str, reply: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(reply, f, ensure_ascii=False)
    os.replace(tmp, path)


def _outbox_fingerprint(to: str, text: str, file_path,
                        voice_path) -> str:
    """Identity of an outbox reply's content, for duplicate detection.

    Two entries written by accident for the same logical message (the
    2026-12-02 incident: one push written twice under a UTC and a local
    timestamp filename) share a fingerprint even though their file
    names differ.
    """
    parts = [to or "", text or "",
             _resolve_outbox_file(file_path) if file_path else "",
             _resolve_outbox_file(voice_path) if voice_path else ""]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def _load_sent_ledger() -> dict:
    try:
        with open(SENT_LEDGER_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_sent_ledger(ledger: dict) -> None:
    tmp = SENT_LEDGER_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ledger, f)
    os.replace(tmp, SENT_LEDGER_FILE)


def flush_outbox(session: dict) -> int:
    """Send every outbox/*.json reply. Returns number completed.

    A reply with a "file" field sends that local file (upload + media
    item); an optional "text" in the same JSON is sent first as its own
    text message, mirroring the official client. A reply with a "voice"
    field sends that local audio file as a voice message after the
    text and file parts. A reply without "file"/"voice" is text-only,
    as before. A reply whose file/voice does not exist is left in
    outbox/ (not moved to processed/) and reported on stderr.

    Progress is tracked inside the reply JSON itself ("_text_sent" /
    "_file_sent" / "_voice_sent"): each part is marked right after it
    succeeds, so a
    retry after a partial failure only sends the parts that are still
    missing — the user never receives the same part twice just because
    a later part failed. Retries of an incomplete reply are throttled
    to one attempt per OUTBOX_RETRY_SECS so a flaky connection cannot
    turn into a burst of attempts.

    Completed replies are fingerprinted into state/sent_ledger.json;
    a fresh entry with the same fingerprint completed within
    DEDUP_WINDOW_SECS is a duplicate write of the same message and is
    filed to processed/ without sending (marked "_deduped").
    """
    _ensure_dirs()
    ledger = _load_sent_ledger()
    _now0 = time.time()
    ledger = {k: v for k, v in ledger.items()
              if _now0 - float(v or 0) < 3600}
    sent = 0
    for name in sorted(os.listdir(OUTBOX_DIR)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(OUTBOX_DIR, name)
        try:
            with open(path) as f:
                reply = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        to = reply.get("to_user_id") or session.get("ilink_user_id")
        text = reply.get("text", "")
        file_path = reply.get("file")
        voice_path = reply.get("voice")
        if not to or (not text and not file_path and not voice_path):
            continue
        if file_path and not os.path.exists(_resolve_outbox_file(file_path)):
            print(f"send failed for {name}: file not found: {file_path}",
                  file=sys.stderr)
            continue
        if voice_path and not os.path.exists(
                _resolve_outbox_file(voice_path)):
            print(f"send failed for {name}: voice file not found: "
                  f"{voice_path}", file=sys.stderr)
            continue
        # Cross-entry dedup: a fresh entry whose content matches one
        # completed within DEDUP_WINDOW_SECS is a duplicate write of
        # the same message, not a new message. File it away without
        # sending. Entries already part-sent are exempt: they are a
        # retry in progress, governed by the per-part flags below.
        fp = _outbox_fingerprint(to, text, file_path, voice_path)
        fresh = not (reply.get("_text_sent") or reply.get("_file_sent")
                     or reply.get("_voice_sent"))
        if fresh and fp in ledger and \
                time.time() - float(ledger[fp]) < DEDUP_WINDOW_SECS:
            reply["_deduped"] = True
            try:
                _save_outbox_reply(path, reply)
            except OSError:
                pass
            os.replace(path, os.path.join(PROCESSED_DIR, "out-" + name))
            print(f"deduped duplicate outbox entry {name}",
                  file=sys.stderr)
            sent += 1
            continue
        now = time.time()
        if now - float(reply.get("_last_attempt") or 0) < OUTBOX_RETRY_SECS:
            continue
        reply["_last_attempt"] = now
        try:
            _save_outbox_reply(path, reply)
        except OSError:
            pass
        context = reply.get("context_token") or _load_context(to)
        try:
            if text and not reply.get("_text_sent"):
                send_text(session, to, text, context)
                reply["_text_sent"] = True
                _save_outbox_reply(path, reply)
            if file_path and not reply.get("_file_sent"):
                send_file(session, to, _resolve_outbox_file(file_path),
                          context, None)
                reply["_file_sent"] = True
                _save_outbox_reply(path, reply)
            if voice_path and not reply.get("_voice_sent"):
                send_voice(session, to, _resolve_outbox_file(voice_path),
                           context, None)
                reply["_voice_sent"] = True
                _save_outbox_reply(path, reply)
        except Exception as exc:
            print(f"send failed for {name}: {exc}", file=sys.stderr)
            continue
        if (not text or reply.get("_text_sent")) and \
                (not file_path or reply.get("_file_sent")) and \
                (not voice_path or reply.get("_voice_sent")):
            ledger[fp] = time.time()
            try:
                _save_sent_ledger(ledger)
            except OSError:
                pass
            os.replace(path, os.path.join(PROCESSED_DIR, "out-" + name))
            sent += 1
    return sent


def cmd_daemon() -> int:
    session = load_session()
    if not session:
        print("error: no session, run login first", file=sys.stderr)
        return 1
    print("daemon started (polling iLink, watching outbox)", flush=True)
    stop = threading.Event()

    def _poll_loop():
        while not stop.is_set():
            try:
                poll_once(session)
            except SessionExpired:
                _ensure_dirs()
                with open(EXPIRED_FLAG, "w") as f:
                    f.write(str(time.time()))
                print("SESSION_EXPIRED: user needs to scan again",
                      flush=True)
                stop.set()
            except BENIGN_POLL_ERRORS:
                # Gateway closed the long-poll without a response; the
                # next loop iteration reconnects. Not an error.
                time.sleep(3)
            except Exception as exc:
                print(f"poll error: {exc}", file=sys.stderr)
                time.sleep(3)

    def _outbox_loop():
        while not stop.is_set():
            try:
                flush_outbox(session)
            except Exception as exc:
                print(f"outbox error: {exc}", file=sys.stderr)
            stop.wait(2)

    t1 = threading.Thread(target=_poll_loop, daemon=True)
    t2 = threading.Thread(target=_outbox_loop, daemon=True)
    t1.start()
    t2.start()
    try:
        while not stop.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        stop.set()
    return 0


def cmd_send(text: str) -> int:
    session = load_session()
    if not session:
        print("error: no session, run login first", file=sys.stderr)
        return 1
    to = session.get("ilink_user_id")
    send_text(session, to, text, _load_context(to))
    print("SEND_OK")
    return 0


def cmd_send_file(to_user_id: str, file_path: str) -> int:
    session = load_session()
    if not session:
        print("error: no session, run login first", file=sys.stderr)
        return 1
    if not os.path.exists(file_path):
        print(f"error: file not found: {file_path}", file=sys.stderr)
        return 1
    send_file(session, to_user_id, file_path, _load_context(to_user_id))
    print("SEND_FILE_OK")
    return 0


def cmd_send_voice(to_user_id: str, audio_path: str) -> int:
    session = load_session()
    if not session:
        print("error: no session, run login first", file=sys.stderr)
        return 1
    if not os.path.exists(audio_path):
        print(f"error: file not found: {audio_path}", file=sys.stderr)
        return 1
    send_voice(session, to_user_id, audio_path, _load_context(to_user_id))
    print("SEND_VOICE_OK")
    return 0


def cmd_status() -> int:
    session = load_session()
    _ensure_dirs()
    info = {
        "logged_in": bool(session),
        "ilink_bot_id": session.get("ilink_bot_id") if session else None,
        "owner": session.get("ilink_user_id") if session else None,
        "session_expired": os.path.exists(EXPIRED_FLAG),
        "inbox_pending": len([n for n in os.listdir(INBOX_DIR)
                              if n.endswith(".json")]),
        "outbox_pending": len([n for n in os.listdir(OUTBOX_DIR)
                               if n.endswith(".json")]),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "login":
        return cmd_login()
    if cmd == "daemon":
        return cmd_daemon()
    if cmd == "poll-once":
        session = load_session()
        if not session:
            print("error: no session", file=sys.stderr)
            return 1
        print(poll_once(session))
        return 0
    if cmd == "send":
        return cmd_send(" ".join(argv[2:]))
    if cmd == "send-file":
        if len(argv) < 4:
            print("usage: ilink.py send-file <to_user_id> <file_path>",
                  file=sys.stderr)
            return 2
        return cmd_send_file(argv[2], " ".join(argv[3:]))
    if cmd == "send-image":
        # Alias of send-file: an image path routes to image_item there.
        if len(argv) < 4:
            print("usage: ilink.py send-image <to_user_id> <image_path>",
                  file=sys.stderr)
            return 2
        return cmd_send_file(argv[2], " ".join(argv[3:]))
    if cmd == "send-voice":
        if len(argv) < 4:
            print("usage: ilink.py send-voice <to_user_id> <audio_path>",
                  file=sys.stderr)
            return 2
        return cmd_send_voice(argv[2], " ".join(argv[3:]))
    if cmd == "status":
        return cmd_status()
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
