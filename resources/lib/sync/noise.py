# -*- coding: utf-8 -*-
"""Noise_IK / Noise_N over 25519_ChaChaPoly_BLAKE2b.

Byte-compatible with the noise-java implementation embedded in Grayjay
Android (SyncSocketSession.nProtocolName / SyncService.protocolName):

  * Noise_IK_25519_ChaChaPoly_BLAKE2b    direct connections + relayed channels
  * Noise_N_25519_ChaChaPoly_BLAKE2b     pairing envelopes + relay blobs

The ChaChaPoly cipher uses the Noise nonce encoding: 4 zero bytes followed by
the 64-bit little-endian packet counter (32-byte padding-to-32 in the state).
"""
import hashlib
import os

from .crypto import chacha20_poly1305 as aead
from .crypto import x25519
from .crypto.hkdf import H as BLAKE2b, HKDF


H_LEN = 64
DH_LEN = 32
KEY_LEN = 32
TAG_LEN = 16

PROTOCOL_NAME = b"Noise_IK_25519_ChaChaPoly_BLAKE2b"
PROTOCOL_NAME_N = b"Noise_N_25519_ChaChaPoly_BLAKE2b"

_BASEPOINT = b"\x09" + b"\x00" * 31  # Curve25519 generator u-coordinate


def _priv_to_pub(priv):
    return x25519.x25519(priv, _BASEPOINT)


def _dh(priv_scalar, pub_bytes):
    return x25519.x25519(priv_scalar, pub_bytes)


def _noise_nonce(n):
    """Noise ChaChaPoly nonce: 4 zero bytes || LE64(counter)."""
    return b"\x00\x00\x00\x00" + int(n).to_bytes(8, "little")


class CipherState:
    """AEAD state with a 32-byte key and a 64-bit nonce. None key = plaintext."""

    def __init__(self):
        self.k = None
        self.n = 0

    def has_key(self):
        return self.k is not None

    def initialize_key(self, key):
        if len(key) != KEY_LEN:
            raise ValueError("key must be 32 bytes")
        self.k = bytes(key)
        self.n = 0

    def set_nonce(self, n):
        self.n = int(n)

    def encrypt_with_ad(self, ad, plaintext):
        if self.k is None:
            return bytes(plaintext)
        if self.n >= (1 << 64):
            raise OverflowError("nonce exhausted")
        nonce = _noise_nonce(self.n)
        out = aead.encrypt(self.k, nonce, bytes(plaintext), ad or b"")
        self.n += 1
        return out

    def decrypt_with_ad(self, ad, ciphertext):
        if self.k is None:
            return bytes(ciphertext)
        if self.n >= (1 << 64):
            raise OverflowError("nonce exhausted")
        nonce = _noise_nonce(self.n)
        pt = aead.decrypt(self.k, nonce, bytes(ciphertext), ad or b"")
        self.n += 1
        return pt

    def fork(self, key=None):
        c = CipherState()
        if key is not None:
            c.initialize_key(key)
        elif self.k is not None:
            c.initialize_key(self.k)
        c.n = self.n
        return c


class SymmetricState:
    def __init__(self, protocol_name):
        if not protocol_name:
            self.h = bytearray(H_LEN)
        elif len(protocol_name) <= H_LEN:
            self.h = bytearray(protocol_name) + bytearray(H_LEN - len(protocol_name))
        else:
            self.h = bytearray(BLAKE2b(protocol_name))
        self.ck = bytearray(self.h)
        self.state = CipherState()

    def mix_hash(self, data):
        self.h = bytearray(BLAKE2b(bytes(self.h) + bytes(data)))

    def mix_key(self, ikm):
        out1, out2 = HKDF(bytes(self.ck), bytes(ikm), 2)
        self.ck = bytearray(out1)
        self.state.initialize_key(out2[:KEY_LEN])

    def encrypt_and_hash(self, plaintext):
        ct = self.state.encrypt_with_ad(bytes(self.h), plaintext)
        self.mix_hash(ct)
        return ct

    def decrypt_and_hash(self, ciphertext):
        # noise-java mixes the ciphertext into h *before* decrypting, using
        # prev_h as the associated data.
        prev_h = bytes(self.h)
        self.mix_hash(ciphertext)
        return self.state.decrypt_with_ad(prev_h, ciphertext)

    def has_key(self):
        return self.state.has_key()

    def split(self):
        out1, out2 = HKDF(bytes(self.ck), b"", 2)
        c1, c2 = CipherState(), CipherState()
        c1.initialize_key(out1[:KEY_LEN])
        c2.initialize_key(out2[:KEY_LEN])
        return c1, c2


class HandshakeState:
    """Drives one side of a Noise handshake.

    `s` is the local static private scalar (32 bytes). `rs` is the remote
    static public key (32 bytes). `patterns` is a list of messages, each a
    list of tokens ("e", "s", "ee", "es", "se", "ss").
    """

    def __init__(self, protocol_name, initiator, prologue, s, rs, patterns):
        self.protocol_name = protocol_name
        self.initiator = initiator
        self.symmetric = SymmetricState(protocol_name)
        self.symmetric.mix_hash(prologue or b"")
        self.s = s
        self.rs = rs
        self.e = None
        self.re = None
        self.patterns = [list(p) for p in patterns]
        self.turn_to_write = initiator
        self._disposed = False
        self._transport = None
        self._pre_messages(initiator)

    @property
    def remote_static_public_key(self):
        return self.rs

    def _pre_messages(self, initiator):
        if initiator:
            if self.rs is not None:
                self.symmetric.mix_hash(self.rs)
        else:
            if self.s is not None:
                self.symmetric.mix_hash(_priv_to_pub(self.s))

    def write_message(self, payload=b""):
        if not self.patterns:
            raise RuntimeError("handshake already complete")
        if not self.turn_to_write:
            raise RuntimeError("expected read_message, not write_message")
        next_pattern = self.patterns.pop(0)
        out = bytearray()
        for token in next_pattern:
            if token == "e":
                out.extend(self._write_e())
            elif token == "s":
                out.extend(self._write_s())
            elif token == "ee":
                self._dh_and_mix_key(self.e[0], self.re)
            elif token == "es":
                if self.initiator:
                    self._dh_and_mix_key(self.e[0], self.rs)
                else:
                    self._dh_and_mix_key(self.s, self.re)
            elif token == "se":
                if self.initiator:
                    self._dh_and_mix_key(self.s, self.re)
                else:
                    self._dh_and_mix_key(self.e[0], self.rs)
            elif token == "ss":
                self._dh_and_mix_key(self.s, self.rs)
            else:
                raise ValueError("unknown token: %s" % token)
        out.extend(self.symmetric.encrypt_and_hash(bytes(payload)))
        self.turn_to_write = False
        transport = self._maybe_split()
        return bytes(out), transport

    def read_message(self, message):
        if not self.patterns:
            raise RuntimeError("handshake already complete")
        if self.turn_to_write:
            raise RuntimeError("expected write_message, not read_message")
        next_pattern = self.patterns.pop(0)
        message = bytes(message)
        pos = 0
        for token in next_pattern:
            if token == "e":
                pos = self._read_e(message, pos)
            elif token == "s":
                pos = self._read_s(message, pos)
            elif token == "ee":
                self._dh_and_mix_key(self.e[0], self.re)
            elif token == "es":
                if self.initiator:
                    self._dh_and_mix_key(self.e[0], self.rs)
                else:
                    self._dh_and_mix_key(self.s, self.re)
            elif token == "se":
                if self.initiator:
                    self._dh_and_mix_key(self.s, self.re)
                else:
                    self._dh_and_mix_key(self.e[0], self.rs)
            elif token == "ss":
                self._dh_and_mix_key(self.s, self.rs)
            else:
                raise ValueError("unknown token: %s" % token)
        payload = self.symmetric.decrypt_and_hash(message[pos:])
        self.turn_to_write = True
        transport = self._maybe_split()
        return payload, transport

    def _maybe_split(self):
        if self.patterns:
            return None
        self._disposed = True
        if self._transport is None:
            c1, c2 = self.symmetric.split()
            self._transport = Transport(self.initiator, c1, c2)
        return self._transport

    def split(self):
        if self.patterns:
            raise RuntimeError("handshake has not finished")
        return self._maybe_split()

    def _write_e(self):
        priv = os.urandom(32)
        pub = _priv_to_pub(priv)
        self.e = (priv, pub)
        self.symmetric.mix_hash(pub)
        return pub

    def _read_e(self, message, pos):
        if len(message) < pos + DH_LEN:
            raise ValueError("handshake message too short for e")
        pub = bytes(message[pos:pos + DH_LEN])
        pos += DH_LEN
        if not any(pub):
            raise ValueError("null remote ephemeral key")
        self.re = pub
        self.symmetric.mix_hash(pub)
        return pos

    def _write_s(self):
        if self.s is None:
            raise RuntimeError("no local static key to send")
        pub = _priv_to_pub(self.s)
        return self.symmetric.encrypt_and_hash(pub)

    def _read_s(self, message, pos):
        length = DH_LEN + (TAG_LEN if self.symmetric.has_key() else 0)
        if len(message) < pos + length:
            raise ValueError("handshake message too short for s")
        ct = bytes(message[pos:pos + length])
        pos += length
        pub = self.symmetric.decrypt_and_hash(ct)
        if len(pub) != DH_LEN:
            raise ValueError("decrypted static key has wrong length")
        self.rs = bytes(pub)
        return pos

    def _dh_and_mix_key(self, priv_scalar, remote_pub):
        if priv_scalar is None or remote_pub is None:
            raise RuntimeError("missing DH operand")
        shared = _dh(priv_scalar, remote_pub)
        if not any(shared):
            raise ValueError("null shared key")
        self.symmetric.mix_key(shared)


class Transport:
    """Bidirectional AEAD transport.

    `sender` encrypts outgoing packets, `receiver` decrypts incoming packets
    (matching noise-java's CipherStatePair after its responder swap).
    """

    def __init__(self, initiator, c1, c2):
        self.initiator = initiator
        self.c1 = c1
        self.c2 = c2
        if initiator:
            self.sender, self.receiver = c1, c2
        else:
            self.sender, self.receiver = c2, c1

    def write_message(self, payload):
        return self.sender.encrypt_with_ad(b"", payload)

    def read_message(self, message):
        return self.receiver.decrypt_with_ad(b"", message)


# -- Pattern definitions -----------------------------------------------------

# IK pattern: <- s; -> e,es,s,ss; <- e,ee,se
PATTERN_IK = [
    ["e", "es", "s", "ss"],
    ["e", "ee", "se"],
]

# N pattern: <- s; -> e,es
PATTERN_N = [
    ["e", "es"],
]


def initiate_ik(prologue, local_static_priv, remote_static_pub):
    return HandshakeState(PROTOCOL_NAME, initiator=True, prologue=prologue,
                          s=local_static_priv, rs=remote_static_pub,
                          patterns=list(PATTERN_IK))


def respond_ik(prologue, local_static_priv):
    return HandshakeState(PROTOCOL_NAME, initiator=False, prologue=prologue,
                          s=local_static_priv, rs=None,
                          patterns=list(PATTERN_IK))


def initiate_n(prologue, remote_static_pub):
    """One-way Noise_N sender. Used to encrypt a blob to a single consumer."""
    return HandshakeState(PROTOCOL_NAME_N, initiator=True, prologue=prologue,
                          s=None, rs=remote_static_pub,
                          patterns=list(PATTERN_N))


def respond_n(prologue, local_static_priv):
    return HandshakeState(PROTOCOL_NAME_N, initiator=False, prologue=prologue,
                          s=local_static_priv, rs=None,
                          patterns=list(PATTERN_N))
