"""Private go2rtc 1.11 Xiaomi API client. Never forward provider responses."""
import base64
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import yaml
from fastapi import HTTPException

from cctv.forms import XiaomiAccount, XiaomiCamera, XiaomiDevice
from cctv.go2rtc import Go2rtc, empty_pipe


def _login_error(response, step):
    """Classify known failures without exposing provider text, cookies or URLs."""
    raw = response.text.strip().lower()
    if response.status_code == 429:
        return HTTPException(429, "Xiaomi is limiting attempts. Wait before signing in again.")
    if raw.startswith("xiaomi: unsupported verify flag"):
        return HTTPException(400, "This Xiaomi verification method is unsupported. Check account security in Mi Home.")
    if raw.startswith("xiaomi: missing ") or raw.startswith("open /") or raw.startswith("write /"):
        return HTTPException(502, "The relay could not complete Xiaomi pairing. Check the local go2rtc installation.")
    if any(part in raw for part in ("timeout", "no such host", "connection refused", "tls handshake")):
        return HTTPException(502, "The relay could not reach Xiaomi. Check this computer’s internet connection.")
    try:
        payload = json.loads(raw.removeprefix("xiaomi: ").removeprefix("&&&start&&&"))
    except ValueError:
        payload = {}
    if isinstance(payload, dict):
        reason = " ".join(str(payload.get(k, "")) for k in ("description", "desc", "message"))
        if "too many" in reason or "too frequent" in reason:
            return HTTPException(429, "Xiaomi is limiting attempts. Wait before signing in again.")
        if "invalid username or password" in reason or "incorrect password" in reason:
            return HTTPException(400, "Xiaomi rejected the account login. Check the account and password in Mi Home.")
        if "captcha" in reason and ("invalid" in reason or "expired" in reason):
            return HTTPException(400, "Xiaomi rejected or expired the image code. Sign in for a new image.")
    stage = {"captcha": " after the image code", "verify": " after the verification code"}.get(step, "")
    return HTTPException(400, f"Xiaomi sign-in stopped{stage}. The cause is unclear. Sign in again.")


class Pairing:
    """One isolated relay per challenge. go2rtc's auth state is process-global.

    The first config path is also the destination for PatchConfig on success.
    A private FIFO supplies empty reads and receives the YAML patch in memory.
    The actual configuration (including Basic auth) still arrives on stdin.
    """

    def __init__(self, region):
        self.region = region
        self.challenge = secrets.token_hex(16)
        self.step = None
        self.relay = Go2rtc()
        self.directory = tempfile.TemporaryDirectory()
        self.pipe = Path(self.directory.name) / "pair"
        self.done = threading.Event()
        self.patch = bytearray()
        self.worker = None

    def _receive(self):
        try:
            empty_pipe(self.pipe, time.monotonic() + 600, self.done)
            fd = os.open(self.pipe, os.O_RDONLY | os.O_NONBLOCK)
            try:
                while not self.done.is_set() and len(self.patch) < 16384:
                    try:
                        block = os.read(fd, 16384)
                        if block:
                            self.patch.extend(block)
                        elif self.patch:
                            break
                    except BlockingIOError:
                        pass
                    self.done.wait(0.02)
            finally:
                os.close(fd)
        except (TimeoutError, OSError):
            return

    def close(self):
        self.done.set()
        self.relay.stop()
        if self.worker:
            self.worker.join(1)
        self.directory.cleanup()
        self.patch.clear()

    def submit(self, fields):
        if not self.worker:
            os.mkfifo(self.pipe, 0o600)
            self.relay.start(patch_pipe=self.pipe)
            self.worker = threading.Thread(target=self._receive, daemon=True)
            self.worker.start()
        response = httpx.post(self.relay.api_base + "/api/xiaomi", headers=self.relay.headers,
                              data=fields, timeout=35, trust_env=False)
        if response.status_code == 401:
            try:
                data = response.json()
            except ValueError:
                raise _login_error(response, self.step) from None
            if not isinstance(data, dict):
                raise _login_error(response, self.step)
            self.challenge = secrets.token_hex(16)
            if data.get("captcha"):
                image = base64.b64decode(data["captcha"], validate=True)
                if len(image) > 512000 or not image.startswith((b"\xff\xd8", b"\x89PNG", b"GIF8")):
                    raise ValueError
                self.step = "captcha"
                return {"challenge": self.challenge, "captcha": data["captcha"]}
            if data.get("verify_phone") or data.get("verify_email"):
                self.step = "verify"
                return {"challenge": self.challenge, "verify": "SMS" if data.get("verify_phone") else "email"}
        if not response.is_success:
            raise _login_error(response, self.step)
        self.worker.join(2)
        ((uid, token),) = yaml.safe_load(bytes(self.patch))["xiaomi"].items()
        if not isinstance(token, str) or not token or len(token) > 8192:
            raise ValueError
        return XiaomiAccount(account_id=str(uid)).account_id, token


# Xiaomi cloud server codes. India is "i2"; "in" is a different code that users
# in India easily pick by mistake, and it lists none of their cameras.
REGIONS = ("i2", "in", "sg", "cn", "de", "ru", "tw", "us")


def _devices_in(account, token):
    relay = Go2rtc()
    relay.set_account(account.account_id, token)
    try:
        relay.start()
        response = httpx.get(relay.api_base + "/api/xiaomi", headers=relay.headers,
                             params={"id": account.account_id, "region": account.region},
                             timeout=30, trust_env=False)
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return parse_devices(response.json(), account)
    finally:
        relay.stop()


def devices(account, token):
    """List cameras in the chosen region, then in the other regions if it has none.

    Each returned device carries the region that actually listed it, so the saved
    stream URL uses that region (a wrong region fails with "permit deny").
    """
    found = _devices_in(account, token)
    if found:
        return found
    for region in REGIONS:
        if region == account.region:
            continue
        try:
            found = _devices_in(account.model_copy(update={"region": region}), token)
        except Exception:
            continue  # Unreachable regional server; keep looking.
        if found:
            return found
    return []


def parse_devices(data, account):
    results = []
    for item in data["sources"]:
        try:
            url = urlsplit(item["url"])
            if (url.scheme, url.username, url.password) != ("xiaomi", account.account_id, account.region):
                continue
            query = parse_qs(url.query)
            device = XiaomiDevice(**account.model_dump(), did=query["did"][0], model=query["model"][0],
                                   name=(item.get("name") or "Mi Home camera")[:100]).model_dump()
            try:
                ip = XiaomiCamera(**device, lan_ip=url.hostname or "").lan_ip
            except ValueError:
                ip = ""
            results.append({**device, "lan_ip": ip})
        except (ValueError, KeyError, TypeError):
            continue
    return results


def test_video(camera, token, active, rows):
    # Reuse the running producer for a saved camera. Never open a second
    # device connection to test an alternate profile while it is live.
    relay = Go2rtc()
    channel = 1000000
    for row in rows:
        if row["source_type"] != "xiaomi" or not row["enabled"]:
            continue
        meta = json.loads(row["source_meta"])
        if meta["did"] == camera.did and active.proc:
            if meta != camera.model_dump(exclude={"name"}):
                raise HTTPException(409, "Save the changed connection first, then test it.")
            relay, channel = active, row["channel"]
            break
    try:
        if relay is not active:
            row = dict(channel=channel, name=camera.name, source_type="xiaomi",
                       source_meta=camera.model_dump(exclude={"name"}))
            relay.write_config("", "", "", [row], tokens={camera.account_id: token})
            relay.start()
        response = httpx.get(relay.api_base + "/api/frame.mp4", headers=relay.headers,
                             params={"src": relay.stream_name(channel)}, timeout=25, trust_env=False)
        if response.is_success and response.content[4:8] == b"ftyp" and b"mdat" in response.content:
            return {"ok": True}
        reason = response.content.lower()
        if b"tutk" in reason and b"unsupported" in reason:
            raise HTTPException(422, "This firmware uses TUTK and cannot stream with this go2rtc version.")
    except httpx.HTTPError:
        pass
    finally:
        if relay is not active:
            relay.stop()
    raise HTTPException(502, "No video reply. Check power, LAN IP and Mi Home region. Try TCP or UDP.")


class Session:
    """Serialized by the dashboard runtime lock. Pending setup is memory-only."""
    def __init__(self):
        self.pair = None
        self.owner = None
        self.setup_key = None
        self.digest = None
        self.pending = {}
        self.expires = self.pair_expires = 0

    def close_pair(self):
        if self.pair:
            self.pair.close()
            self.pair = None
        self.owner = None

    def reset(self):
        self.close_pair()
        self.pending.clear()
        self.setup_key = self.digest = None

    def expire(self):
        now = time.monotonic()
        if self.setup_key and now >= self.expires:
            self.reset()
        elif self.pair and now >= self.pair_expires:
            self.close_pair()

    def begin(self, digest):
        self.reset()
        self.digest = digest
        self.setup_key = secrets.token_urlsafe()
        self.expires = time.monotonic() + 1800
        return self.setup_key

    def sign_in(self, owner, body):
        if hasattr(body, "username"):
            self.close_pair()
            self.pair = Pairing(body.region)
            self.owner = owner
            self.pair_expires = time.monotonic() + 300
            fields = {"username": body.username, "password": body.password}
        elif self.pair and self.owner == owner and self.pair.challenge == body.challenge:
            fields = {self.pair.step: body.code}
        else:
            raise HTTPException(409, "Verification expired. Sign in again.")
        try:
            result = self.pair.submit(fields)
            if isinstance(result, dict):
                return result
            uid, token = result
            region = self.pair.region
        except Exception:
            self.close_pair()
            raise
        self.close_pair()
        return uid, token, region
