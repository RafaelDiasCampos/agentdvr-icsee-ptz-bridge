"""The PTZ subset of the iCSee/XMEye (Sofia) DVRIP protocol."""

import base64
import hashlib
import json
import os
import socket
import struct
import time


# Wire formats and encrypted transport derived from dbuezas/icsee-ptz.
# Copyright notices for the upstream implementations are in LICENSES.txt.
HEADER = struct.Struct("<BB2xII2xHI")
LOGIN = 1000
SYSTEM_INFO = 1020
PTZ_CONTROL = 1400
MONITOR_CLAIM = 1413
OK = (100, 515)
MOVE = 65535
STOP = -1
SOFIA_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
# Public vendor protocol constant. Camera authentication still uses Sofia login.
VENDOR_AES_KEY = b"dashoiahfarqdasr"


class DVRIPError(Exception):
    """The camera failed to complete a command."""


def sofia_hash(password):
    digest = hashlib.md5(password.encode("utf-8")).digest()
    pairs = zip(digest[::2], digest[1::2])
    return "".join(SOFIA_ALPHABET[(a + b) % 62] for a, b in pairs)


def cipher():
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as error:
        raise DVRIPError("Encrypted DVRIP requires the cryptography package") from error
    return Cipher(algorithms.AES(VENDOR_AES_KEY), modes.CBC(bytes(16)))


class DVRIP:
    def __init__(self, host, port, username, password, channel, step):
        self.host = host
        self.port = port
        self.username = username
        self.password_hash = sofia_hash(password)
        self.channel = channel
        self.step = step
        self.socket = None
        self.session = 0
        self.sequence = 0
        self.encrypted = False
        self.plain_messages = set()
        self.expires_at = 0

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None

    def connect(self):
        if self.socket is not None and time.monotonic() < self.expires_at:
            return
        self.close()
        try:
            reply = self._login()
            try:
                probe = self._named_request(SYSTEM_INFO, "SystemInfo")
            except TimeoutError:
                # No reply is different from an empty reply. Reopen the socket
                # before sending anything else so a late reply can't be reused.
                self.close()
                reply = self._login()
            else:
                if not probe:
                    self._negotiate_encryption()
            alive = int(reply.get("AliveInterval") or 20)
            self.expires_at = time.monotonic() + max(1, min(alive - 1, 15))
        except (DVRIPError, OSError, TypeError, ValueError) as error:
            self.close()
            if isinstance(error, DVRIPError):
                raise
            raise DVRIPError(f"Cannot establish DVRIP session ({error})") from error

    def _login(self):
        self.socket = socket.create_connection((self.host, self.port), timeout=2)
        self.session = self.sequence = 0
        self.encrypted = False
        self.plain_messages.clear()
        reply = self._request(LOGIN, {
            "EncryptType": "MD5",
            "LoginType": "DVRIP-Web",
            "PassWord": self.password_hash,
            "UserName": self.username,
        })
        if reply.get("Ret") not in OK:
            raise DVRIPError(f"Camera rejected DVRIP login (Ret {reply.get('Ret')})")
        try:
            self.session = int(reply["SessionID"], 16)
        except (KeyError, TypeError, ValueError) as error:
            raise DVRIPError("Camera login reply has no valid session ID") from error
        return reply

    def _negotiate_encryption(self):
        reply = self._request(MONITOR_CLAIM, {
            "Name": "OPMonitor",
            "OPMonitor": {
                "Action": "Claim",
                "Parameter": {
                    "Channel": 0,
                    "CombinMode": "CONNECT_ALL",
                    "StreamType": "Main",
                    "TransMode": "TCP",
                },
            },
            "DHParameter": {"RandomStrA": base64.b64encode(os.urandom(3)).decode()},
            "SessionID": f"0x{self.session:08X}",
        })
        if "NotEncryptMsgID" in reply:
            self.plain_messages = {int(message) for message in reply["NotEncryptMsgID"]}
            self.encrypted = True

    def _read(self, size, deadline):
        result = bytearray()
        while len(result) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out reading the DVRIP reply")
            self.socket.settimeout(remaining)
            data = self.socket.recv(size - len(result))
            if not data:
                raise ConnectionError("Camera closed the DVRIP connection")
            result.extend(data)
        return bytes(result)

    def _request(self, message, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\0"
        encrypted = self.encrypted and message not in self.plain_messages
        if encrypted:
            encryptor = cipher().encryptor()
            padded = body + bytes(-len(body) % 16)
            body = base64.b64encode(encryptor.update(padded) + encryptor.finalize()) + b"\0"
        packet = HEADER.pack(255, int(encrypted), self.session, self.sequence, message, len(body))
        self.socket.settimeout(2)
        self.socket.sendall(packet + body)
        deadline = time.monotonic() + 2
        marker, version, session, _, _, size = HEADER.unpack(self._read(HEADER.size, deadline))
        if marker != 255 or size > 1024 * 1024:
            raise DVRIPError("Invalid DVRIP reply header")
        self.session = session
        body = self._read(size, deadline).rstrip(b"\0\r\n \t")
        if not body:
            return {}
        self.sequence = (self.sequence + 1) & 0xFFFFFFFF
        if body[:1] not in (b"{", b"[") and (self.encrypted or version == 1):
            decryptor = cipher().decryptor()
            encrypted_body = base64.b64decode(body, validate=True)
            body = (decryptor.update(encrypted_body) + decryptor.finalize()).rstrip(b"\0\r\n \t")
        try:
            reply = json.loads(body)
        except ValueError as error:
            raise DVRIPError("Invalid DVRIP reply body") from error
        if not isinstance(reply, dict):
            raise DVRIPError("DVRIP reply must be an object")
        return reply

    def _named_request(self, message, name, **fields):
        return self._request(message, {"Name": name, "SessionID": f"0x{self.session:08X}", **fields})

    def ptz(self, command, preset=MOVE, step=None):
        payload = {
            "Command": command,
            "Parameter": {
                "AUX": {"Number": 0, "Status": "On"},
                "Channel": self.channel,
                "MenuOpts": "Enter",
                "Pattern": "Start",
                "Preset": preset,
                "Step": self.step if step is None else step,
                "Tour": 0,
            },
        }
        try:
            reply = self._named_request(PTZ_CONTROL, "OPPTZControl", OPPTZControl=payload)
        except (DVRIPError, OSError, ValueError):
            self.close()
            raise
        if reply.get("Ret") not in OK:
            raise DVRIPError(f"Camera did not acknowledge {command} (Ret {reply.get('Ret')})")

    def stop(self):
        self.connect()
        try:
            self.ptz("DirectionUp", STOP, step=5)
        except (OSError, ValueError):
            # A lost reply or a stale connection is safe to retry for stop.
            self.connect()
            self.ptz("DirectionUp", STOP, step=5)
