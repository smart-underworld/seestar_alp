"""Whole-message RPC encryption used by Seestar firmware 10.03+ on port 4700.

Once a client passes ``verify_client``, the scope hands back a ``key_envelope``
and from then on rejects (and disconnects on) plaintext commands. The envelope
is a 48-byte session secret RSA-OAEP wrapped to the interop key. Each message
travels as one ``rpc1:<base64>`` line holding::

    secret[:16] | counter (u64 BE) | nonce (12) | ciphertext | GCM tag (16)

where the nonce is a 4-byte per-direction prefix followed by the counter.

Firmware 9.75 also sends an envelope but without ``msg_fmt``; it (and a 10.03
scope configured with ``can_encrypt=0``) stays plaintext.
"""

import base64
import binascii
import struct

# cryptography is imported where it is used: it is only needed for
# authentication, and the app must still start without it.

PREFIX = "rpc1:"

_ENVELOPE_LABEL = b"seestar-rpc-envelope-v1:"
_KDF_INFO = b"seestar-rpc-v1/json/"
_CLIENT_TO_SERVER = (b"c2s", b"\x00")
_SERVER_TO_CLIENT = (b"s2c", b"\x01")
_SECRET_LEN = 48
_HEADER_LEN = 36  # session id (16) + counter (8) + nonce (12)
_TAG_LEN = 16
# AAD context: namespace "json" with empty method and field names, each
# length-prefixed (the same layout the firmware uses for single fields).
_AAD_CONTEXT = b"\x00\x04json" + b"\x00\x00" * 3


class RpcCryptoError(Exception):
    """The envelope or a message could not be decrypted."""


def wants_message_crypto(result) -> bool:
    """True if a ``verify_client`` result asks for whole-message encryption."""
    envelope = result.get("key_envelope") if isinstance(result, dict) else None
    return isinstance(envelope, dict) and envelope.get("msg_fmt") == "rpc1"


class RpcSession:
    """Keys and send counter for one connection.

    Not thread-safe: the caller must serialise ``encrypt`` with the socket
    write, because the scope rejects a counter that arrives out of order.
    """

    def __init__(self, secret: bytes):
        if len(secret) != _SECRET_LEN:
            raise RpcCryptoError(f"session secret is {len(secret)} bytes, expected 48")
        self._session_id = secret[:16]
        self._send = self._derive(secret, _CLIENT_TO_SERVER)
        self._recv = self._derive(secret, _SERVER_TO_CLIENT)
        self._send_counter = 0

    @staticmethod
    def _derive(secret: bytes, direction):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        label, aad_byte = direction
        okm = HKDF(
            algorithm=hashes.SHA256(),
            length=20,
            salt=secret[:16],
            info=_KDF_INFO + label,
        ).derive(secret[16:])
        return AESGCM(okm[:16]), okm[16:], aad_byte

    @classmethod
    def from_envelope(cls, private_key_pem: bytes, challenge: str, envelope: dict):
        """Unwrap ``result.key_envelope``. The wrap is bound to ``challenge``."""
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        try:
            key = serialization.load_pem_private_key(private_key_pem, password=None)
            secret = key.decrypt(
                base64.b64decode(envelope["data"], validate=True),
                padding.OAEP(
                    mgf=padding.MGF1(hashes.SHA256()),
                    algorithm=hashes.SHA256(),
                    label=_ENVELOPE_LABEL + challenge.encode("utf-8"),
                ),
            )
        except (KeyError, TypeError, ValueError, binascii.Error) as e:
            raise RpcCryptoError(f"could not unwrap key envelope: {e!r}") from e
        return cls(secret)

    @staticmethod
    def _aad(aad_byte: bytes, header: bytes) -> bytes:
        return b"seestar-field-v1" + aad_byte + header + _AAD_CONTEXT

    def encrypt(self, message: str) -> str:
        """Return the ``rpc1:`` line (without CRLF) for one JSON message."""
        cipher, nonce_prefix, aad_byte = self._send
        self._send_counter += 1
        counter = struct.pack(">Q", self._send_counter)
        nonce = nonce_prefix + counter
        header = self._session_id + counter + nonce
        sealed = cipher.encrypt(
            nonce, message.encode("utf-8"), self._aad(aad_byte, header)
        )
        return PREFIX + base64.b64encode(header + sealed).decode("ascii")

    def decrypt(self, line: str) -> str:
        """Return the JSON message inside one ``rpc1:`` line from the scope."""
        from cryptography.exceptions import InvalidTag

        cipher, nonce_prefix, aad_byte = self._recv
        if not line.startswith(PREFIX):
            raise RpcCryptoError("not an rpc1 message")
        try:
            frame = base64.b64decode(line[len(PREFIX) :], validate=True)
        except (ValueError, binascii.Error) as e:
            raise RpcCryptoError(f"bad base64: {e}") from e
        if len(frame) < _HEADER_LEN + _TAG_LEN or frame[:16] != self._session_id:
            raise RpcCryptoError("message is not for this session")
        header = frame[:_HEADER_LEN]
        counter, nonce = header[16:24], header[24:]
        if nonce != nonce_prefix + counter:
            raise RpcCryptoError("unexpected nonce")
        try:
            plain = cipher.decrypt(
                nonce, frame[_HEADER_LEN:], self._aad(aad_byte, header)
            )
            return plain.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError) as e:
            raise RpcCryptoError(f"could not decrypt message: {e!r}") from e
