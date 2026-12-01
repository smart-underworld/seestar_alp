"""Firmware 10.03 whole-message RPC encryption (device/rpc_crypto.py) and its
use on the scope connection."""

import base64
import json
import socket
import threading

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from device.rpc_crypto import RpcCryptoError, RpcSession, wants_message_crypto
from device.seestar_device import Seestar
from tests.test_seestar_device import DummyLogger

# Recorded from the real 10.03 (app 3.5.0) zwoair_imager running in emulator/.
# The secret belonged to that one throwaway connection.
FW_SECRET = bytes.fromhex(
    "2a7bd0e7ce184ba1d2e6a832bec06244e0da409b793bdbe2"
    "8b5f129c75930bc7f1bd5f6bdc3cd6a45915e800d5d36bfb"
)
# The client's first message, which the firmware accepted and answered.
FW_ACCEPTED_LINE = (
    "rpc1:KnvQ584YS6HS5qgyvsBiRAAAAAAAAAABkkhIQwAAAAAAAAABpdWtSDV6rTu0rNHdYqqkEdv6"
    "73ddKTe2/1PgzXpKdQZT3DIHapjxFeVkI6H4gXk5XEwzawSYKRY="
)
# The firmware's reply to get_view_state.
FW_REPLY_LINE = (
    "rpc1:KnvQ584YS6HS5qgyvsBiRAAAAAAAAAADP9vGGQAAAAAAAAADfsU/NLKfhbDuqOlmwllB6cu9"
    "paFCjkNt//evNZIAEyvGbZSDPNtH1C554PTERGzCe2yBPu9D93tPQWXBdVi7qzg/SG+gfPpDMbIo"
    "otsWeeNbjuBNNaf6u2GbdvBZBrbBFpCPcDo9LozGzCswYojbP1+XHF0="
)


def test_encrypt_matches_line_accepted_by_firmware():
    message = json.dumps({"id": 10, "method": "get_device_state"})
    assert RpcSession(FW_SECRET).encrypt(message) == FW_ACCEPTED_LINE


def test_decrypt_firmware_reply():
    reply = json.loads(RpcSession(FW_SECRET).decrypt(FW_REPLY_LINE))
    assert reply["method"] == "get_view_state"
    assert reply["id"] == 12
    assert reply["code"] == 0


def test_send_counter_changes_every_message():
    session = RpcSession(FW_SECRET)
    assert session.encrypt("{}") != session.encrypt("{}")


@pytest.mark.parametrize(
    "line",
    [
        "{}",
        "rpc1:!!!!",
        "rpc1:QUJD",
        FW_REPLY_LINE[:-8] + "AAAAAAA=",  # corrupted tag
    ],
)
def test_decrypt_rejects_bad_lines(line):
    with pytest.raises(RpcCryptoError):
        RpcSession(FW_SECRET).decrypt(line)


def test_only_msg_fmt_rpc1_asks_for_message_crypto():
    # 9.75, and 10.03 with can_encrypt=0, send an envelope without msg_fmt.
    envelope = {"version": 1, "cipher": "AES-128-GCM", "data": "QUJD"}
    assert not wants_message_crypto({"key_envelope": envelope})
    assert wants_message_crypto({"key_envelope": {**envelope, "msg_fmt": "rpc1"}})
    assert not wants_message_crypto(0)


@pytest.fixture(scope="module")
def interop_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _wrap(key, challenge, secret):
    wrapped = key.public_key().encrypt(
        secret,
        padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=b"seestar-rpc-envelope-v1:" + challenge.encode(),
        ),
    )
    return base64.b64encode(wrapped).decode()


def test_envelope_is_bound_to_the_challenge(interop_key):
    envelope = {"data": _wrap(interop_key, "CHALLENGE", FW_SECRET)}
    RpcSession.from_envelope(_pem(interop_key), "CHALLENGE", envelope)
    with pytest.raises(RpcCryptoError):
        RpcSession.from_envelope(_pem(interop_key), "OTHER", envelope)


class _Scope10_03:
    """A socket behaving like firmware 10.03: plaintext until verify_client,
    then rpc1 only."""

    def __init__(self, key, msg_fmt="rpc1", answer_verify=True):
        self.key = key
        self.msg_fmt = msg_fmt
        self.answer_verify = answer_verify
        self.session = None
        self.received = []  # (was_encrypted, message)
        self._outbox = b""
        self._lock = threading.Lock()

    def gettimeout(self):
        return None

    def settimeout(self, _t):
        pass

    def close(self):
        pass

    def _push(self, message, encrypted):
        text = json.dumps(message)
        if encrypted:
            text = self.session.encrypt(text)
        with self._lock:
            self._outbox += (text + "\r\n").encode()

    def sendall(self, payload):
        line = payload.decode().rstrip("\r\n")
        encrypted = line.startswith("rpc1:")
        request = json.loads(self.session.decrypt(line) if encrypted else line)
        self.received.append((encrypted, request))
        method = request["method"]
        reply = {"jsonrpc": "2.0", "method": method, "id": request["id"], "code": 0}
        if method == "get_verify_str":
            self._push({**reply, "result": {"str": "CHALLENGE"}}, False)
        elif method == "verify_client":
            if not self.answer_verify:
                return
            envelope = {"version": 1, "data": _wrap(self.key, "CHALLENGE", FW_SECRET)}
            if self.msg_fmt:
                envelope["msg_fmt"] = self.msg_fmt
            self._push({**reply, "result": {"key_envelope": envelope}}, False)
            if self.msg_fmt == "rpc1":
                self.session = RpcSession(FW_SECRET)
                # The device side sends with the s2c keys and reads with c2s.
                self.session._send, self.session._recv = (
                    self.session._recv,
                    self.session._send,
                )
            # An event straight behind the reply, in the same chunk.
            self._push({"Event": "PiStatus", "temp": 30}, self.session is not None)
        else:
            self._push({**reply, "result": "ok"}, self.session is not None)

    def recv(self, _n):
        with self._lock:
            data, self._outbox = self._outbox, b""
        if not data:
            raise socket.timeout()
        return data


def _seestar(key, scope):
    seestar = Seestar(DummyLogger(), "127.0.0.1", 4700, "TestScope", 1, True)
    seestar._interop_pem = _pem(key)
    seestar.s = scope
    seestar.is_connected = True
    return seestar


def _run_receive_until(seestar, done):
    """Drive the real receive loop until ``done()`` is true."""
    seestar.is_watch_events = True
    thread = threading.Thread(target=seestar.receive_message_thread_fn, daemon=True)
    seestar.get_msg_thread = thread
    thread.start()
    try:
        deadline = threading.Event()
        for _ in range(100):
            if done():
                return
            deadline.wait(0.05)
        raise AssertionError("receive thread never got there")
    finally:
        seestar.is_watch_events = False
        thread.join(5)


def test_commands_and_replies_are_encrypted_after_authentication(interop_key):
    scope = _Scope10_03(interop_key)
    seestar = _seestar(interop_key, scope)

    assert seestar.authenticate() is True
    cmdid = seestar.send_message_param({"method": "get_device_state"})

    assert [(e, m["method"]) for e, m in scope.received] == [
        (False, "get_verify_str"),
        (False, "verify_client"),
        (True, "get_device_state"),
    ]
    _run_receive_until(seestar, lambda: cmdid in seestar.response_dict)
    assert seestar.response_dict[cmdid]["result"] == "ok"
    assert seestar.event_state["PiStatus"]["temp"] == 30


def test_reauthentication_while_receive_thread_runs(interop_key):
    """The receive thread must install the keys itself: the next line in the
    same chunk as the verify_client reply is already encrypted."""
    scope = _Scope10_03(interop_key)
    seestar = _seestar(interop_key, scope)
    seestar.is_watch_events = True
    thread = threading.Thread(target=seestar.receive_message_thread_fn, daemon=True)
    seestar.get_msg_thread = thread
    thread.start()
    try:
        assert seestar.authenticate() is True
        for _ in range(100):
            if "PiStatus" in seestar.event_state:
                break
            threading.Event().wait(0.05)
        assert seestar.event_state["PiStatus"]["temp"] == 30
        assert (
            seestar.send_message_param_sync({"method": "pi_get_time"})["result"] == "ok"
        )
        assert scope.received[-1][0] is True
    finally:
        seestar.is_watch_events = False
        thread.join(5)


@pytest.mark.parametrize("msg_fmt", [None, "something-else"])
def test_envelope_without_rpc1_stays_plaintext(interop_key, msg_fmt):
    scope = _Scope10_03(interop_key, msg_fmt=msg_fmt)
    seestar = _seestar(interop_key, scope)

    assert seestar.authenticate() is True
    seestar.send_message_param({"method": "get_device_state"})

    assert scope.received[-1] == (False, scope.received[-1][1])


def test_commands_are_held_while_verify_client_is_unanswered(interop_key):
    """The scope requires encryption before the client has the keys, so a
    plaintext command in that window gets the socket closed."""
    scope = _Scope10_03(interop_key, answer_verify=False)
    seestar = _seestar(interop_key, scope)
    seestar._send_json(
        {"id": None, "method": "verify_client", "params": {"data": "CHALLENGE"}}
    )
    sender = threading.Thread(
        target=seestar.send_message_param, args=({"method": "pi_get_time"},)
    )
    sender.start()
    sender.join(0.3)
    assert [m["method"] for _, m in scope.received] == ["verify_client"]

    seestar._end_verify()
    sender.join(5)
    assert [m["method"] for _, m in scope.received] == ["verify_client", "pi_get_time"]


def test_reconnect_state_reset_drops_the_session(interop_key):
    scope = _Scope10_03(interop_key)
    seestar = _seestar(interop_key, scope)
    assert seestar.authenticate() is True

    seestar.disconnect()
    scope.session = None
    seestar.s = scope
    seestar.send_message_param({"method": "pi_get_time"})

    assert scope.received[-1][0] is False


def test_wrong_key_fails_authentication(interop_key):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    seestar = _seestar(interop_key, _Scope10_03(other))

    assert seestar.authenticate() is False
