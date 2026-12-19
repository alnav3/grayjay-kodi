# -*- coding: utf-8 -*-
"""SyncSocketSession + ChannelRelayed: wire-compatible with Grayjay Android.

This is a direct port of the Kotlin files under
``app/src/main/java/com/futo/platformplayer/sync/internal/``:

  * SyncSocketSession.kt  (direct Noise IK session, relay session, streams,
                           relayed channels, connection-info + record RPCs)
  * Channel.kt            (ChannelSocket, ChannelRelayed)
  * SyncSession.kt        (logical device session with 1+ channels)
  * SyncStream.kt         (large DATA reassembly)

Wire format after the Noise handshake:
    [4 LE ciphertext_len][ciphertext]
plaintext:
    [4 LE size][1 opcode][1 sub_opcode][1 content_encoding][payload]
where ``size == len(plaintext) - 4``.
"""
import base64
import gzip
import json
import socket
import struct
import threading
import time
import uuid

from . import noise
from .opcodes import (
    APP_ID, ContentEncoding, LinkType, NotifyOpcode, Opcode, RelayOpcode,
    RequestOpcode, ResponseOpcode, StreamOpcode, SyncErrorCode,
)
from .util import b64, canon_key, json_dumps, unb64


CURRENT_VERSION = 5
MINIMUM_VERSION = 4
MAXIMUM_PACKET_SIZE = 65535 - 16
MAXIMUM_PACKET_SIZE_ENCRYPTED = MAXIMUM_PACKET_SIZE + 16
HEADER_SIZE = 7
MAXIMUM_STREAM_SIZE = 10_000_000


def _log(msg, level="info"):
    try:
        from ..kodiutils import log
        log(msg, level)
    except Exception:
        pass


def _authorizable_ok(authorizable):
    if authorizable is None:
        return False
    val = getattr(authorizable, "is_authorized", None)
    if val is None:
        val = getattr(authorizable, "isAuthorized", None)
    try:
        if callable(val):
            val = val()
        if val is None:
            val = authorizable()
        return bool(val)
    except Exception:
        return False


class _Waiter(object):
    """Small blocking future used to bridge Kotlin Deferred/co-routines."""

    def __init__(self):
        self._event = threading.Event()
        self._result = None
        self._error = None

    def set_result(self, value):
        if not self._event.is_set():
            self._result = value
            self._event.set()

    def set_error(self, error):
        if not self._event.is_set():
            self._error = error
            self._event.set()

    def done(self):
        return self._event.is_set()

    def wait(self, timeout=None):
        if not self._event.wait(timeout):
            raise TimeoutError("sync request timed out")
        if self._error is not None:
            raise self._error
        return self._result


def _recv_exact(sock, n):
    chunks = []
    got = 0
    while got < n:
        chunk = sock.recv(n - got)
        if not chunk:
            raise ConnectionError("socket disconnected")
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def _send_all(sock, data):
    sock.sendall(data)


def perform_version_check(sock):
    """Both sides write their version first, then read the peer's."""
    _send_all(sock, struct.pack("<i", CURRENT_VERSION))
    raw = _recv_exact(sock, 4)
    remote = struct.unpack("<i", raw)[0]
    if remote < MINIMUM_VERSION:
        raise ValueError("incompatible sync version %d (need >=%d)"
                         % (remote, MINIMUM_VERSION))
    return remote


def _recv_raw_frame(sock):
    size = struct.unpack("<i", _recv_exact(sock, 4))[0]
    if size < 0 or size > MAXIMUM_PACKET_SIZE_ENCRYPTED:
        raise ValueError("invalid handshake frame size %d" % size)
    return _recv_exact(sock, size)


def _send_raw_frame(sock, data):
    _send_all(sock, struct.pack("<i", len(data)) + bytes(data))


def _local_ipv4_ipv6():
    ips4, ips6 = [], []
    seen = set()

    def add(ip):
        if not ip or ip in seen:
            return
        if ip.startswith("127.") or ip == "::1" or ip == "0.0.0.0" or ip == "::":
            return
        if ip.startswith("169.254.") or ip.lower().startswith("fe80:"):
            return
        if ":" in ip:
            ips6.append(ip)
        else:
            ips4.append(ip)
        seen.add(ip)

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            add(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    return ips4, ips6


def local_ipv4_addresses():
    ips4, _ = _local_ipv4_ipv6()
    return ips4


# -- legacy/raw handshake helpers (used by off-Kodi tooling/tests) ----------
def read_version(sock):
    return perform_version_check(sock)


def write_version(sock):
    return perform_version_check(sock)


def _build_pairing_envelope_bytes(remote_static_pub, pairing_code):
    h = noise.initiate_n(b"", bytes(remote_static_pub))
    msg, _ = h.write_message(str(pairing_code).encode("utf-8"))
    return msg


def build_pairing_envelope(pubkey_remote, pairing_code):
    pub = unb64(pubkey_remote) if isinstance(pubkey_remote, str) else bytes(pubkey_remote)
    return _build_pairing_envelope_bytes(pub, pairing_code)


def parse_pairing_envelope(pubkey_remote, envelope, priv_local):
    h = noise.respond_n(b"", bytes(priv_local))
    payload, _ = h.read_message(bytes(envelope))
    return payload.decode("utf-8")


def initiate_ik_handshake(sock, local_static_priv, remote_static_pub,
                          pairing_code=None):
    hs = noise.initiate_ik(b"", bytes(local_static_priv),
                           bytes(remote_static_pub))
    pairing_msg = b""
    if pairing_code is not None:
        pairing_msg = _build_pairing_envelope_bytes(remote_static_pub,
                                                    pairing_code)
    ik_msg1, _ = hs.write_message(b"")
    body = struct.pack("<II", APP_ID, len(pairing_msg)) + pairing_msg + ik_msg1
    _send_raw_frame(sock, body)
    return hs, remote_static_pub


def initiate_recv_ik_msg2(sock):
    return _recv_raw_frame(sock)


def respond_ik_handshake(sock, local_static_priv, expected_pairing_code=None,
                         check_pairing=None):
    body = _recv_raw_frame(sock)
    if len(body) < 8:
        raise ValueError("handshake frame too short")
    app_id = struct.unpack_from("<I", body, 0)[0]
    pairing_len = struct.unpack_from("<i", body, 4)[0]
    if pairing_len < 0 or pairing_len > 128 or len(body) < 8 + pairing_len:
        raise ValueError("invalid pairing message length %d" % pairing_len)
    pairing_msg = body[8:8 + pairing_len]
    main_msg = body[8 + pairing_len:]
    pairing_code = None
    if pairing_len > 0:
        pairing_code = parse_pairing_envelope(None, pairing_msg, local_static_priv)
    if check_pairing is not None and not check_pairing(pairing_code):
        raise ValueError("pairing rejected")
    hs = noise.respond_ik(b"", bytes(local_static_priv))
    hs.read_message(main_msg)
    msg2, transport = hs.write_message(b"")
    _send_raw_frame(sock, msg2)
    return transport, hs.remote_static_public_key, pairing_code


class _AlwaysAuthorized(object):
    is_authorized = True


class SyncStream(object):
    def __init__(self, expected_size, opcode, subopcode, content_encoding):
        if expected_size > MAXIMUM_STREAM_SIZE:
            raise ValueError("%d exceeded maximum size %d"
                             % (expected_size, MAXIMUM_STREAM_SIZE))
        if expected_size < 0:
            raise ValueError("negative stream size")
        self.buffer = bytearray(expected_size)
        self.expected_size = expected_size
        self.opcode = opcode
        self.subopcode = subopcode
        self.content_encoding = content_encoding
        self.bytes_received = 0
        self.is_complete = False

    def add(self, data, offset=0, length=None):
        if length is None:
            length = len(data) - offset
        remaining = self.expected_size - self.bytes_received
        if length > remaining:
            raise ValueError("More bytes received %d than expected remaining %d"
                             % (length, remaining))
        self.buffer[self.bytes_received:self.bytes_received + length] = \
            data[offset:offset + length]
        self.bytes_received += length
        self.is_complete = self.bytes_received == self.expected_size

    def get_bytes(self):
        return bytes(self.buffer)


class _BaseChannel(object):
    link_type = LinkType.NONE
    remote_public_key = None
    remote_version = None
    authorizable = None
    sync_session = None
    pairing_validated = False

    def __init__(self):
        self._on_data = None
        self._on_close = None

    def set_data_handler(self, cb):
        self._on_data = cb

    def set_close_handler(self, cb):
        self._on_close = cb

    def invoke_data_handler(self, opcode, subopcode, data):
        cb = self._on_data
        if cb:
            cb(self, opcode, subopcode, data)


class ChannelSocket(_BaseChannel):
    """A direct TCP Noise IK connection wrapped as a SyncSession channel."""

    link_type = LinkType.DIRECT

    def __init__(self, session):
        _BaseChannel.__init__(self)
        self.session = session

    @property
    def remote_public_key(self):
        return self.session.remote_public_key

    @property
    def remote_version(self):
        return self.session.remote_version

    @property
    def authorizable(self):
        return self.session.authorizable

    @authorizable.setter
    def authorizable(self, value):
        self.session.authorizable = value

    def send(self, opcode, subopcode=0, data=None, content_encoding=None):
        self.session.send(opcode, subopcode, data, content_encoding)

    def close(self):
        self.session.stop()
        if self._on_close:
            try:
                self._on_close(self)
            except Exception:
                pass


class ChannelRelayed(_BaseChannel):
    """A Noise IK channel tunnelled through the relay server."""

    link_type = LinkType.RELAYED

    def __init__(self, session, local_priv, public_key, initiator):
        _BaseChannel.__init__(self)
        self.session = session
        self.local_priv = local_priv
        self._public_key_b64 = canon_key(public_key)
        self.initiator = initiator
        self.connection_id = 0
        self.disposed = False
        self.pairing_code = None
        self._send_lock = threading.Lock()
        self._decrypt_lock = threading.Lock()
        self._last_pong = time.time()
        self._ping_interval = 5.0
        self._disconnect_timeout = 30.0
        self.pairing_validated = False
        remote_pub = unb64(self._public_key_b64)
        if len(remote_pub) != 32:
            raise ValueError("public key must be 32 bytes")
        if initiator:
            self._handshake = noise.initiate_ik(b"", local_priv, remote_pub)
        else:
            self._handshake = noise.respond_ik(b"", local_priv)
        self._transport = None

    @property
    def remote_public_key(self):
        return self._public_key_b64

    @property
    def remote_version(self):
        return getattr(self, "_remote_version", None)

    def set_remote_version(self, v):
        self._remote_version = v

    # -- callbacks ---------------------------------------------------------
    def invoke_data_handler(self, opcode, subopcode, data):
        if opcode == Opcode.PONG:
            self._last_pong = time.time()
            return
        if self._on_data:
            self._on_data(self, opcode, subopcode, data)

    def _throw_if_disposed(self):
        if self.disposed:
            raise RuntimeError("ChannelRelayed is disposed")

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        if self.disposed:
            return
        self.disposed = True
        conn_id = self.connection_id
        if conn_id:
            try:
                self.session.send_relay_error(conn_id, SyncErrorCode.CONNECTION_CLOSED)
            except Exception as exc:
                _log("ChannelRelayed: failed to send relay error: %s" % exc, "debug")
        self._transport = None
        self._handshake = None
        if self._on_close:
            try:
                self._on_close(self)
            except Exception:
                pass

    def _complete_handshake(self, remote_version, transport):
        self._throw_if_disposed()
        self._remote_version = remote_version
        remote_key = None
        if self._handshake is not None:
            remote_key = self._handshake.remote_static_public_key
        if remote_key:
            self._public_key_b64 = b64(remote_key)
        self._handshake = None
        self._transport = transport
        _log("ChannelRelayed: completed handshake for connectionId %s"
             % self.connection_id, "info")
        if remote_version is not None and remote_version >= 5:
            self._start_ping_loop()

    def _start_ping_loop(self):
        self._last_pong = time.time()

        def loop():
            while not self.disposed:
                time.sleep(self._ping_interval)
                if self.disposed:
                    break
                if time.time() - self._last_pong > self._disconnect_timeout:
                    _log("ChannelRelayed: timed out waiting for PONG; closing", "warning")
                    self.close()
                    break
                try:
                    self.send(Opcode.PING, 0)
                except Exception as exc:
                    _log("ChannelRelayed: ping loop failed: %s" % exc, "debug")
                    self.close()
                    break

        t = threading.Thread(target=loop, name="sync-channel-ping", daemon=True)
        t.start()

    # -- crypto ------------------------------------------------------------
    def _send_packet(self, packet):
        self._throw_if_disposed()
        with self._send_lock:
            if self._transport is None:
                raise RuntimeError("ChannelRelayed transport not ready")
            encrypted = self._transport.write_message(packet)
            relayed = struct.pack("<q", self.connection_id) + encrypted
            # Outer packet: RELAY / DATA (0); the relay server forwards it to
            # the peer as RELAYED_DATA (1).
            self.session.send(Opcode.RELAY, RelayOpcode.DATA, relayed,
                              ContentEncoding.RAW)

    def decrypt(self, encrypted_payload):
        self._throw_if_disposed()
        with self._decrypt_lock:
            if self._transport is None:
                raise RuntimeError("ChannelRelayed transport not ready")
            return self._transport.read_message(bytes(encrypted_payload))

    def send_error(self, error_code):
        self._throw_if_disposed()
        with self._send_lock:
            packet = struct.pack("<i", int(error_code))
            encrypted = self._transport.write_message(packet)
            relayed = struct.pack("<q", self.connection_id) + encrypted
            self.session.send(Opcode.RELAY, RelayOpcode.ERROR, relayed,
                              ContentEncoding.RAW)

    # -- connection setup messages ----------------------------------------
    def send_request_transport(self, request_id, public_key_b64, app_id=APP_ID,
                               pairing_code=None):
        self._throw_if_disposed()
        public_key_bytes = unb64(public_key_b64)
        if len(public_key_bytes) != 32:
            raise ValueError("Public key must be 32 bytes")
        with self._send_lock:
            msg1, _ = self._handshake.write_message(b"")
            pairing_msg = b""
            if pairing_code is not None:
                p_hs = noise.initiate_n(b"", public_key_bytes)
                pairing_msg, _ = p_hs.write_message(pairing_code.encode("utf-8"))
            packet = struct.pack("<II", int(request_id) & 0xffffffff,
                                 int(app_id) & 0xffffffff)
            packet += public_key_bytes
            packet += struct.pack("<i", len(pairing_msg)) + pairing_msg
            packet += struct.pack("<i", len(msg1)) + msg1
            # Android sends this as REQUEST/TRANSPORT (1), not TRANSPORT_RELAYED.
            self.session.send(Opcode.REQUEST, RequestOpcode.TRANSPORT, packet,
                              ContentEncoding.RAW)

    def send_response_transport(self, remote_version, request_id,
                                handshake_message):
        self._throw_if_disposed()
        with self._send_lock:
            payload, _ = self._handshake.read_message(bytes(handshake_message))
            msg2, transport = self._handshake.write_message(b"")
            response = struct.pack("<iqi", 0, int(self.connection_id),
                                   int(request_id))
            response += struct.pack("<i", len(msg2)) + msg2
            self._complete_handshake(remote_version, transport)
            self.session.send(Opcode.RESPONSE, ResponseOpcode.TRANSPORT,
                              response, ContentEncoding.RAW)

    def handle_transport_relayed(self, remote_version, connection_id,
                                 handshake_message):
        self._throw_if_disposed()
        with self._decrypt_lock:
            self.connection_id = int(connection_id)
            payload, transport = self._handshake.read_message(
                bytes(handshake_message))
            self._complete_handshake(remote_version, transport)

    # -- data sending ------------------------------------------------------
    def send(self, opcode, subopcode=0, data=None, content_encoding=None):
        self._throw_if_disposed()
        ce = content_encoding
        processed = b"" if data is None else bytes(data)
        if data is not None and ce == ContentEncoding.GZIP:
            if opcode == Opcode.DATA:
                processed = gzip.compress(processed, mtime=0)
            else:
                _log("ChannelRelayed: gzip not supported for opcode %s, falling back"
                     % opcode, "debug")
                ce = ContentEncoding.RAW
        if ce is None:
            ce = ContentEncoding.RAW

        encryption_overhead = 16
        conn_id_size = 8
        max_data_per_packet = (MAXIMUM_PACKET_SIZE - HEADER_SIZE -
                               conn_id_size - encryption_overhead - 16)

        if data is not None and len(processed) > max_data_per_packet:
            stream_id = self.session.generate_stream_id()
            send_offset = 0
            total = len(processed)
            while send_offset < total:
                bytes_remaining = total - send_offset
                bytes_to_send = min(max_data_per_packet - 8 - HEADER_SIZE + 4,
                                    bytes_remaining)
                if send_offset == 0:
                    stream_op = StreamOpcode.START
                    stream_data = struct.pack("<ii", stream_id, total)
                    stream_data += bytes([opcode & 0xFF, subopcode & 0xFF,
                                          ce & 0xFF])
                    stream_data += processed[send_offset:send_offset + bytes_to_send]
                else:
                    stream_data = struct.pack("<ii", stream_id, send_offset)
                    stream_data += processed[send_offset:send_offset + bytes_to_send]
                    stream_op = (StreamOpcode.DATA
                                 if bytes_to_send < bytes_remaining
                                 else StreamOpcode.END)
                full_packet = struct.pack(
                    "<IBBB", len(stream_data) + HEADER_SIZE - 4,
                    Opcode.STREAM, stream_op, ContentEncoding.RAW)
                full_packet += stream_data
                self._send_packet(full_packet)
                send_offset += bytes_to_send
        else:
            packet = struct.pack("<IBBB", len(processed) + HEADER_SIZE - 4,
                                 opcode & 0xFF, subopcode & 0xFF, ce & 0xFF)
            if processed:
                packet += processed
            self._send_packet(packet)


class SyncSocketSession(object):
    """A single TCP connection to a peer or to the relay server."""

    def __init__(self, remote_address, local_priv, sock,
                 on_close=None, on_handshake_complete=None, on_data=None,
                 on_new_channel=None, on_channel_established=None,
                 is_handshake_allowed=None):
        self.socket = sock
        self.remote_address = remote_address
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self._local_priv = bytes(local_priv)
        self.local_public_key = b64(noise._priv_to_pub(self._local_priv))
        self.remote_public_key = None
        self.remote_version = -1
        self.authorizable = None
        self.transport = None
        self.pairing_code_present = None
        self.device_name = None
        self._on_close = on_close
        self._on_handshake_complete = on_handshake_complete
        self._on_data = on_data
        self._on_new_channel = on_new_channel
        self._on_channel_established = on_channel_established
        self._is_handshake_allowed = is_handshake_allowed

        self._send_lock = threading.Lock()
        self._started = False
        self._stopped = False
        self._stop_event = threading.Event()
        self._streams = {}
        self._streams_lock = threading.Lock()
        self._stream_id = 0
        self._stream_id_lock = threading.Lock()
        self._request_id = 0
        self._request_id_lock = threading.Lock()
        self._channels = {}  # connection_id -> ChannelRelayed
        self._channels_lock = threading.Lock()
        self._pending = {}  # request_id -> (kind, waiter)
        self._pending_lock = threading.Lock()
        self._pending_channels = {}  # request_id -> (channel, waiter)
        self._last_pong = time.time()
        self._ping_interval = 5.0
        self._disconnect_timeout = 30.0
        self._thread = None

    # -- properties --------------------------------------------------------
    @property
    def started(self):
        return self._started

    @property
    def is_authorized(self):
        return _authorizable_ok(self.authorizable)

    def generate_stream_id(self):
        with self._stream_id_lock:
            val = self._stream_id
            self._stream_id += 1
            return val

    def _generate_request_id(self):
        with self._request_id_lock:
            val = self._request_id
            self._request_id += 1
            return val

    # -- socket I/O --------------------------------------------------------
    def _send_frame(self, plaintext):
        with self._send_lock:
            if self.transport is None:
                raise RuntimeError("sync transport not ready")
            encrypted = self.transport.write_message(plaintext)
            _send_all(self.socket, struct.pack("<i", len(encrypted)) + encrypted)

    def _recv_frame(self):
        size = struct.unpack("<i", _recv_exact(self.socket, 4))[0]
        if size <= 0:
            raise ConnectionError("invalid frame size %d" % size)
        if size > MAXIMUM_PACKET_SIZE_ENCRYPTED:
            raise ConnectionError("frame too large: %d" % size)
        ciphertext = _recv_exact(self.socket, size)
        return self.transport.read_message(ciphertext)

    # -- handshakes --------------------------------------------------------
    def handshake_as_initiator(self, remote_public_key_b64, app_id=APP_ID,
                               pairing_code=None):
        self.remote_version = perform_version_check(self.socket)
        _log("sync handshake initiator: remote version %d" % self.remote_version,
             "debug")
        remote_pub = unb64(remote_public_key_b64)
        if len(remote_pub) != 32:
            raise ValueError("Public key must be 32 bytes")
        hs = noise.initiate_ik(b"", self._local_priv, remote_pub)
        pairing_msg = b""
        if pairing_code is not None:
            p_hs = noise.initiate_n(b"", remote_pub)
            pairing_msg, _ = p_hs.write_message(str(pairing_code).encode("utf-8"))
            if len(pairing_msg) > 128:
                raise ValueError("pairing message too long")
        main_msg, _ = hs.write_message(b"")
        body = struct.pack("<II", int(app_id) & 0xffffffff,
                           len(pairing_msg)) + pairing_msg + main_msg
        _send_raw_frame(self.socket, body)
        response = _recv_raw_frame(self.socket)
        payload, transport = hs.read_message(response)
        if transport is None:
            transport = hs.split()
        self.transport = transport
        remote_key = hs.remote_static_public_key or remote_pub
        self.remote_public_key = b64(remote_key)

    def handshake_as_responder(self):
        self.remote_version = perform_version_check(self.socket)
        _log("sync handshake responder: remote version %d" % self.remote_version,
             "debug")
        body = _recv_raw_frame(self.socket)
        if len(body) < 8:
            raise ValueError("handshake frame too short")
        app_id = struct.unpack_from("<I", body, 0)[0]
        pairing_len = struct.unpack_from("<i", body, 4)[0]
        if pairing_len < 0 or pairing_len > 128:
            raise ValueError("invalid pairing message length %d" % pairing_len)
        offset = 8
        if len(body) < offset + pairing_len:
            raise ValueError("handshake frame truncated in pairing message")
        pairing_msg = body[offset:offset + pairing_len]
        offset += pairing_len
        main_msg = body[offset:]

        pairing_code = None
        if pairing_len > 0:
            p_hs = noise.respond_n(b"", self._local_priv)
            plaintext, _ = p_hs.read_message(pairing_msg)
            pairing_code = plaintext.decode("utf-8")

        responder = noise.respond_ik(b"", self._local_priv)
        _, _ = responder.read_message(main_msg)
        remote_pub = responder.remote_static_public_key
        remote_pub_b64 = b64(remote_pub)
        allowed = True
        if self._is_handshake_allowed is not None:
            try:
                allowed = bool(self._is_handshake_allowed(
                    LinkType.DIRECT, self, remote_pub_b64, pairing_code, app_id))
            except Exception as exc:
                _log("sync is_handshake_allowed failed: %s" % exc, "warning")
                allowed = False
        if not allowed:
            self.pairing_code_present = None
            self.stop()
            return False
        msg2, transport = responder.write_message(b"")
        _send_raw_frame(self.socket, msg2)
        self.transport = transport
        self.remote_public_key = remote_pub_b64
        self.pairing_code_present = pairing_code or None
        return True

    # -- lifecycle ---------------------------------------------------------
    def start_as_initiator(self, remote_public_key_b64, app_id=APP_ID,
                           pairing_code=None):
        self._started = True

        def run():
            try:
                self.handshake_as_initiator(remote_public_key_b64, app_id,
                                            pairing_code)
                if self._on_handshake_complete:
                    self._on_handshake_complete(self)
                self._start_ping_loop()
                self.receive_loop()
            except Exception as exc:
                _log("sync initiator failed: %s" % exc, "debug")
            finally:
                self.stop()

        self._thread = threading.Thread(target=run, name="sync-initiator",
                                        daemon=True)
        self._thread.start()

    def run_as_initiator(self, remote_public_key_b64, app_id=APP_ID,
                         pairing_code=None):
        self._started = True
        try:
            self.handshake_as_initiator(remote_public_key_b64, app_id,
                                        pairing_code)
            if self._on_handshake_complete:
                self._on_handshake_complete(self)
            self._start_ping_loop()
            self.receive_loop()
        except Exception as exc:
            _log("sync initiator failed: %s" % exc, "debug")
        finally:
            self.stop()

    def start_as_responder(self):
        self._started = True

        def run():
            try:
                if self.handshake_as_responder():
                    if self._on_handshake_complete:
                        self._on_handshake_complete(self)
                    self._start_ping_loop()
                    self.receive_loop()
            except Exception as exc:
                _log("sync responder failed: %s" % exc, "debug")
            finally:
                self.stop()

        self._thread = threading.Thread(target=run, name="sync-responder",
                                        daemon=True)
        self._thread.start()

    def _start_ping_loop(self):
        if self.remote_version < 5:
            return
        self._last_pong = time.time()

        def loop():
            while self._started and not self._stopped:
                if self._stop_event.wait(self._ping_interval):
                    break
                if self._stopped:
                    break
                if time.time() - self._last_pong > self._disconnect_timeout:
                    _log("sync session timed out waiting for PONG; closing",
                         "warning")
                    self.stop()
                    break
                try:
                    self.send(Opcode.PING)
                except Exception as exc:
                    _log("sync ping loop failed: %s" % exc, "debug")
                    self.stop()
                    break

        threading.Thread(target=loop, name="sync-ping", daemon=True).start()

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._started = False
        self._stop_event.set()
        # Fail pending requests so callers don't hang forever.
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for _kind, waiter in pending:
            waiter.set_error(ConnectionError("session closed"))
        with self._channels_lock:
            pend_channels = list(self._pending_channels.values())
            channels = list(self._channels.values())
            self._pending_channels.clear()
            self._channels.clear()
        for ch, waiter in pend_channels:
            try:
                ch.close()
            except Exception:
                pass
            waiter.set_error(ConnectionError("session closed"))
        for ch in channels:
            try:
                ch.close()
            except Exception:
                pass
        with self._streams_lock:
            self._streams.clear()
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.socket.close()
        except OSError:
            pass
        if self._on_close:
            try:
                self._on_close(self)
            except Exception:
                pass
        _log("sync session closed", "debug")

    def close(self):
        self.stop()

    # -- receive loop ------------------------------------------------------
    def receive_loop(self):
        try:
            while not self._stopped and self._started:
                plaintext = self._recv_frame()
                self._handle_data(plaintext, None)
        except Exception as exc:
            _log("sync receive loop ended: %s" % exc, "debug")
        finally:
            self.stop()

    def _handle_data(self, plaintext, source_channel):
        data = bytes(plaintext)
        if len(data) < HEADER_SIZE:
            raise ValueError("Packet must be at least %d bytes" % HEADER_SIZE)
        size = struct.unpack_from("<i", data, 0)[0]
        if size != len(data) - 4:
            raise ValueError("Incomplete packet received")
        opcode = data[4]
        subopcode = data[5]
        ce = data[6]
        payload = data[HEADER_SIZE:]
        self._handle_packet(opcode, subopcode, payload, ce, source_channel)

    def _handle_packet(self, opcode, subopcode, data, content_encoding,
                       source_channel):
        data = bytes(data)
        if content_encoding == ContentEncoding.GZIP:
            if opcode != Opcode.DATA:
                raise ValueError("gzip is not supported for opcode %s" % opcode)
            data = gzip.decompress(data)

        if opcode == Opcode.PING:
            if source_channel is not None:
                source_channel.send(Opcode.PONG)
            else:
                self.send(Opcode.PONG)
            return
        if opcode == Opcode.PONG:
            if source_channel is not None:
                source_channel.invoke_data_handler(opcode, subopcode, data)
            else:
                self._last_pong = time.time()
            return
        if opcode == Opcode.REQUEST:
            self._handle_request(subopcode, data, source_channel)
            return
        if opcode == Opcode.RESPONSE:
            self._handle_response(subopcode, data, source_channel)
            return
        if opcode == Opcode.NOTIFY:
            self._handle_notify(subopcode, data, source_channel)
            return
        if opcode == Opcode.RELAY:
            self._handle_relay(subopcode, data, source_channel)
            return

        if not self.is_authorized:
            return
        if opcode == Opcode.STREAM:
            if subopcode == StreamOpcode.START:
                if len(data) < 11:
                    raise ValueError("STREAM START too short")
                sid, expected_size = struct.unpack_from("<ii", data, 0)
                op = data[8]
                sub = data[9]
                ce = data[10]
                stream = SyncStream(expected_size, op, sub, ce)
                if len(data) > 11:
                    stream.add(data, 11, len(data) - 11)
                with self._streams_lock:
                    self._streams[sid] = stream
            elif subopcode == StreamOpcode.DATA:
                if len(data) < 8:
                    raise ValueError("STREAM DATA too short")
                sid, expected_offset = struct.unpack_from("<ii", data, 0)
                with self._streams_lock:
                    stream = self._streams.get(sid)
                if stream is None:
                    raise ValueError("Received data for sync stream that does not exist")
                if expected_offset != stream.bytes_received:
                    raise ValueError("Expected offset does not match received bytes")
                if len(data) > 8:
                    stream.add(data, 8, len(data) - 8)
            elif subopcode == StreamOpcode.END:
                if len(data) < 8:
                    raise ValueError("STREAM END too short")
                sid, expected_offset = struct.unpack_from("<ii", data, 0)
                with self._streams_lock:
                    stream = self._streams.pop(sid, None)
                if stream is None:
                    raise ValueError("Received data for sync stream that does not exist")
                if expected_offset != stream.bytes_received:
                    raise ValueError("Expected offset does not match received bytes")
                if len(data) > 8:
                    stream.add(data, 8, len(data) - 8)
                if not stream.is_complete:
                    raise ValueError("After sync stream end, the stream must be complete")
                self._handle_packet(stream.opcode, stream.subopcode,
                                    stream.get_bytes(), stream.content_encoding,
                                    source_channel)
            return
        if opcode == Opcode.DATA:
            if source_channel is not None:
                source_channel.invoke_data_handler(opcode, subopcode, data)
            elif self._on_data:
                self._on_data(self, opcode, subopcode, data)
            return
        _log("sync: unknown opcode %s/%s" % (opcode, subopcode), "debug")

    # -- notify ------------------------------------------------------------
    def _handle_notify(self, subopcode, data, source_channel):
        if subopcode in (NotifyOpcode.AUTHORIZED, NotifyOpcode.UNAUTHORIZED):
            if source_channel is not None:
                source_channel.invoke_data_handler(Opcode.NOTIFY, subopcode, data)
            elif self._on_data:
                self._on_data(self, Opcode.NOTIFY, subopcode, data)

    # -- relay -------------------------------------------------------------
    def send_relay_error(self, connection_id, error_code):
        packet = struct.pack("<qi", int(connection_id), int(error_code))
        self.send(Opcode.RELAY, RelayOpcode.RELAY_ERROR, packet,
                  ContentEncoding.RAW)

    def _handle_relay(self, subopcode, data, source_channel):
        if subopcode == RelayOpcode.RELAYED_DATA:
            if len(data) < 8:
                _log("sync: RELAYED_DATA packet too short", "warning")
                return
            connection_id = struct.unpack_from("<q", data, 0)[0]
            with self._channels_lock:
                channel = self._channels.get(connection_id)
            if channel is None:
                _log("sync: no channel for connectionId %s" % connection_id, "debug")
                return
            try:
                decrypted = channel.decrypt(data[8:])
                self._handle_data(decrypted, channel)
            except Exception as exc:
                _log("sync: exception handling relayed data: %s" % exc, "warning")
                try:
                    channel.send_error(SyncErrorCode.CONNECTION_CLOSED)
                except Exception:
                    pass
                channel.close()
                with self._channels_lock:
                    self._channels.pop(connection_id, None)
        elif subopcode == RelayOpcode.RELAYED_ERROR:
            if len(data) < 8:
                _log("sync: RELAYED_ERROR packet too short", "warning")
                return
            connection_id = struct.unpack_from("<q", data, 0)[0]
            with self._channels_lock:
                channel = self._channels.get(connection_id)
            if channel is None:
                self.send_relay_error(connection_id, SyncErrorCode.NOT_FOUND)
                return
            try:
                decrypted = channel.decrypt(data[8:])
                error_code = struct.unpack_from("<i", decrypted, 0)[0]
                _log("sync: received relayed error %s on connectionId %s"
                     % (error_code, connection_id), "debug")
            except Exception as exc:
                _log("sync: failed to decrypt relayed error: %s" % exc, "debug")
            channel.close()
            with self._channels_lock:
                self._channels.pop(connection_id, None)
        elif subopcode == RelayOpcode.RELAY_ERROR:
            if len(data) < 12:
                _log("sync: RELAY_ERROR packet too short", "warning")
                return
            connection_id, error_code = struct.unpack_from("<qi", data, 0)
            with self._channels_lock:
                channel = self._channels.pop(connection_id, None)
            if channel is None:
                _log("sync: relay error %s for unknown connectionId %s"
                     % (error_code, connection_id), "debug")
                return
            _log("sync: received relay error %s on connectionId %s"
                 % (error_code, connection_id), "debug")
            channel.close()
            with self._pending_lock:
                match = None
                for req_id, pair in list(self._pending_channels.items()):
                    if pair[0] is channel:
                        match = (req_id, pair)
                        break
                if match:
                    self._pending_channels.pop(match[0], None)
            if match:
                match[1][1].set_error(Exception(
                    "Relayed channel closed (error %s)" % error_code))

    # -- requests ----------------------------------------------------------
    def _handle_request(self, subopcode, data, source_channel):
        if subopcode != RequestOpcode.TRANSPORT_RELAYED:
            _log("sync: unhandled request opcode %s" % subopcode, "debug")
            return
        if len(data) < 60:
            _log("sync: TRANSPORT_RELAYED packet too short", "warning")
            return
        offset = 0
        remote_version = struct.unpack_from("<i", data, offset)[0]; offset += 4
        connection_id = struct.unpack_from("<q", data, offset)[0]; offset += 8
        request_id = struct.unpack_from("<i", data, offset)[0]; offset += 4
        app_id = struct.unpack_from("<I", data, offset)[0]; offset += 4
        public_key_bytes = data[offset:offset + 32]; offset += 32
        pairing_len = struct.unpack_from("<i", data, offset)[0]; offset += 4
        if pairing_len < 0 or pairing_len > 128:
            raise ValueError("Pairing message length exceeds maximum 128")
        if len(data) < offset + pairing_len + 4:
            _log("sync: TRANSPORT_RELAYED truncated", "warning")
            return
        pairing_msg = data[offset:offset + pairing_len]; offset += pairing_len
        channel_len = struct.unpack_from("<i", data, offset)[0]; offset += 4
        if len(data) - offset != channel_len:
            _log("sync: invalid TRANSPORT_RELAYED packet size", "warning")
            return
        channel_msg = data[offset:offset + channel_len]
        public_key = b64(public_key_bytes)

        pairing_code = None
        if pairing_len > 0:
            p_hs = noise.respond_n(b"", self._local_priv)
            plaintext, _ = p_hs.read_message(pairing_msg)
            pairing_code = plaintext.decode("utf-8")

        allowed = True
        if self._is_handshake_allowed is not None:
            try:
                allowed = bool(self._is_handshake_allowed(
                    LinkType.RELAYED, self, public_key, pairing_code, app_id))
            except Exception as exc:
                _log("sync relay handshake check failed: %s" % exc, "warning")
                allowed = False
        if public_key == self.local_public_key:
            allowed = False
        if not allowed:
            rp = struct.pack("<iqi", 7, int(connection_id), int(request_id))
            self.send(Opcode.RESPONSE, ResponseOpcode.TRANSPORT, rp,
                      ContentEncoding.RAW)
            return
        channel = ChannelRelayed(self, self._local_priv, public_key,
                                 initiator=False)
        channel.connection_id = connection_id
        channel.pairing_code = pairing_code
        channel.pairing_validated = bool(pairing_code)
        if self._on_new_channel:
            self._on_new_channel(self, channel)
        with self._channels_lock:
            self._channels[connection_id] = channel
        channel.send_response_transport(remote_version, request_id, channel_msg)
        if self._on_channel_established:
            self._on_channel_established(self, channel, True)

    # -- responses ---------------------------------------------------------
    def _waiter_for(self, request_id, kind):
        with self._pending_lock:
            pair = self._pending.get(request_id)
            if pair and (kind is None or pair[0] == kind):
                return pair[1]
        return None

    def _pop_waiter(self, request_id):
        with self._pending_lock:
            pair = self._pending.pop(request_id, None)
        return pair[1] if pair else None

    def _handle_response(self, subopcode, data, source_channel):
        if len(data) < 8:
            _log("sync: response packet too short", "warning")
            return
        request_id, status = struct.unpack_from("<ii", data, 0)
        body = data[8:]

        if subopcode == ResponseOpcode.CONNECTION_INFO:
            waiter = self._pop_waiter(request_id)
            if not waiter:
                return
            if status == 0:
                try:
                    waiter.set_result(self.parse_connection_info(body))
                except Exception as exc:
                    waiter.set_error(exc)
            else:
                waiter.set_result(None)
            return

        if subopcode == ResponseOpcode.TRANSPORT_RELAYED:
            with self._pending_lock:
                pending = self._pending_channels.pop(request_id, None)
            if not pending:
                return
            channel, waiter = pending
            if status == 0:
                try:
                    if len(body) < 16:
                        raise ValueError("RESPONSE_TRANSPORT packet too short")
                    remote_version = struct.unpack_from("<i", body, 0)[0]
                    connection_id = struct.unpack_from("<q", body, 4)[0]
                    msg_len = struct.unpack_from("<i", body, 12)[0]
                    if len(body) - 16 != msg_len:
                        raise ValueError("Invalid RESPONSE_TRANSPORT packet size")
                    handshake_msg = body[16:16 + msg_len]
                    channel.handle_transport_relayed(remote_version,
                                                     connection_id,
                                                     handshake_msg)
                    with self._channels_lock:
                        self._channels[connection_id] = channel
                    waiter.set_result(channel)
                    if self._on_channel_established:
                        self._on_channel_established(self, channel, False)
                except Exception as exc:
                    try:
                        channel.close()
                    except Exception:
                        pass
                    waiter.set_error(exc)
            else:
                try:
                    channel.close()
                except Exception:
                    pass
                waiter.set_error(Exception(
                    "Relayed transport request %s failed with code %s"
                    % (request_id, status)))
            return

        if subopcode in (ResponseOpcode.PUBLISH_RECORD,
                         ResponseOpcode.BULK_PUBLISH_RECORD):
            waiter = self._pop_waiter(request_id)
            if waiter:
                waiter.set_result(status == 0)
            return

        if subopcode in (ResponseOpcode.DELETE_RECORD,
                         ResponseOpcode.BULK_DELETE_RECORD):
            waiter = self._pop_waiter(request_id)
            if waiter:
                waiter.set_result(status == 0)
            return

        if subopcode == ResponseOpcode.LIST_RECORD_KEYS:
            waiter = self._pop_waiter(request_id)
            if not waiter:
                return
            if status != 0:
                waiter.set_error(Exception("Error listing keys: status code %d"
                                           % status))
                return
            try:
                if len(body) < 4:
                    raise ValueError("list response truncated")
                count = struct.unpack_from("<i", body, 0)[0]
                offset = 4
                keys = []
                for _ in range(count):
                    if offset >= len(body):
                        raise ValueError("list response truncated")
                    klen = body[offset]
                    offset += 1
                    key = body[offset:offset + klen].decode("utf-8")
                    offset += klen
                    if offset + 8 > len(body):
                        raise ValueError("list response truncated at timestamp")
                    ts = struct.unpack_from("<q", body, offset)[0]
                    offset += 8
                    keys.append((key, ts))
                waiter.set_result(keys)
            except Exception as exc:
                waiter.set_error(exc)
            return

        if subopcode == ResponseOpcode.GET_RECORD:
            waiter = self._pop_waiter(request_id)
            if not waiter:
                return
            if status == 0:
                try:
                    if len(body) < 4:
                        raise ValueError("get response truncated")
                    blob_len = struct.unpack_from("<i", body, 0)[0]
                    if len(body) < 4 + blob_len + 8:
                        raise ValueError("get response truncated")
                    blob = body[4:4 + blob_len]
                    timestamp = struct.unpack_from("<q", body, 4 + blob_len)[0]
                    data_result = self._decrypt_record_blob(blob)
                    waiter.set_result((data_result, timestamp))
                except Exception as exc:
                    waiter.set_error(exc)
            elif status == 2:
                waiter.set_result(None)
            else:
                waiter.set_error(Exception("Error getting record: status %d"
                                           % status))
            return

        if subopcode == ResponseOpcode.BULK_GET_RECORD:
            waiter = self._pop_waiter(request_id)
            if not waiter:
                return
            if status != 0:
                waiter.set_error(Exception("Error getting bulk records: status %d"
                                           % status))
                return
            try:
                if len(body) < 1:
                    raise ValueError("bulk get response truncated")
                count = body[0]
                offset = 1
                records = {}
                for _ in range(count):
                    if offset + 32 > len(body):
                        raise ValueError("bulk get truncated publisher")
                    publisher = b64(body[offset:offset + 32])
                    offset += 32
                    blob_len = struct.unpack_from("<i", body, offset)[0]
                    offset += 4
                    blob = body[offset:offset + blob_len]
                    offset += blob_len
                    timestamp = struct.unpack_from("<q", body, offset)[0]
                    offset += 8
                    records[publisher] = (self._decrypt_record_blob(blob),
                                          timestamp)
                waiter.set_result(records)
            except Exception as exc:
                waiter.set_error(exc)
            return

        if subopcode == ResponseOpcode.BULK_CONNECTION_INFO:
            waiter = self._pop_waiter(request_id)
            if not waiter:
                return
            try:
                if len(body) < 1:
                    raise ValueError("bulk connection info truncated")
                count = body[0]
                offset = 1
                result = {}
                for _ in range(count):
                    if offset + 33 > len(body):
                        raise ValueError("bulk connection info truncated")
                    pub = b64(body[offset:offset + 32])
                    offset += 32
                    st = body[offset]
                    offset += 1
                    if st == 0:
                        size = struct.unpack_from("<i", body, offset)[0]
                        offset += 4
                        info_data = body[offset:offset + size]
                        offset += size
                        result[pub] = self.parse_connection_info(info_data)
                waiter.set_result(result)
            except Exception as exc:
                waiter.set_error(exc)
            return

    # -- connection info parsing ------------------------------------------
    def _decrypt_record_blob(self, blob):
        if len(blob) < 48:
            raise ValueError("record blob too short")
        h = noise.respond_n(b"", self._local_priv)
        _, transport = h.read_message(blob[:48])
        offset = 48
        chunks = []
        while offset + 4 <= len(blob):
            chunk_len = struct.unpack_from("<i", blob, offset)[0]
            offset += 4
            if offset + chunk_len > len(blob):
                raise ValueError("record chunk truncated")
            encrypted_chunk = blob[offset:offset + chunk_len]
            offset += chunk_len
            chunks.append(transport.read_message(encrypted_chunk))
        if not chunks:
            raise ValueError("record blob has no chunks")
        return b"".join(chunks)

    def parse_connection_info(self, data):
        if len(data) < 1:
            raise ValueError("connection info truncated")
        offset = 0
        ip_size = data[offset]
        offset += 1
        remote_ip_bytes = data[offset:offset + ip_size]
        offset += ip_size
        remote_ip = ".".join(str(b) for b in remote_ip_bytes)
        if len(data) < offset + 48:
            raise ValueError("connection info handshake truncated")
        handshake_message = data[offset:offset + 48]
        offset += 48
        ciphertext = data[offset:]
        h = noise.respond_n(b"", self._local_priv)
        _, transport = h.read_message(handshake_message)
        decrypted = transport.read_message(ciphertext)
        return self._parse_info_blob(decrypted, remote_ip)

    @staticmethod
    def _parse_info_blob(info, remote_ip=""):
        offset = 0
        port = struct.unpack_from("<H", info, offset)[0]; offset += 2
        name_len = info[offset]; offset += 1
        name = info[offset:offset + name_len].decode("utf-8", "replace")
        offset += name_len
        ipv4_count = info[offset]; offset += 1
        ipv4 = []
        for _ in range(ipv4_count):
            raw = info[offset:offset + 4]; offset += 4
            ipv4.append(".".join(str(b) for b in raw))
        ipv6_count = info[offset]; offset += 1
        ipv6 = []
        for _ in range(ipv6_count):
            raw = info[offset:offset + 16]; offset += 16
            ipv6.append(":".join("%02x" % b for b in raw))
        allow_local_direct = info[offset] != 0; offset += 1
        allow_remote_direct = info[offset] != 0; offset += 1
        allow_remote_hole_punched = info[offset] != 0; offset += 1
        allow_remote_relayed = info[offset] != 0; offset += 1
        return {
            "port": port,
            "name": name,
            "remote_ip": remote_ip,
            "ipv4_addresses": ipv4,
            "ipv6_addresses": ipv6,
            "allow_local_direct": allow_local_direct,
            "allow_remote_direct": allow_remote_direct,
            "allow_remote_hole_punched": allow_remote_hole_punched,
            "allow_remote_relayed": allow_remote_relayed,
        }

    # -- public send API ---------------------------------------------------
    def send(self, opcode, subopcode=0, data=None, content_encoding=None):
        """Send one packet, gzip-encoding DATA payloads if requested and
        transparently splitting overlong payloads into STREAM packets."""
        if self.transport is None:
            raise RuntimeError("sync transport not ready")
        _log("sync send opcode=%s sub=%s" % (opcode, subopcode), "debug")
        ce = content_encoding
        if data is None:
            processed = b""
        else:
            processed = bytes(data)
        if ce == ContentEncoding.GZIP and data is not None:
            if opcode == Opcode.DATA:
                processed = gzip.compress(processed, mtime=0)
            else:
                _log("sync: gzip not supported on opcode %s, falling back" % opcode,
                     "debug")
                ce = ContentEncoding.RAW
        if ce is None:
            ce = ContentEncoding.RAW

        if len(processed) + HEADER_SIZE > MAXIMUM_PACKET_SIZE:
            segment_size = MAXIMUM_PACKET_SIZE - HEADER_SIZE
            stream_id = self.generate_stream_id()
            send_offset = 0
            total = len(processed)
            while send_offset < total:
                bytes_remaining = total - send_offset
                if send_offset == 0:
                    stream_op = StreamOpcode.START
                    bytes_to_send = segment_size - 4 - HEADER_SIZE
                    stream_data = struct.pack("<ii", stream_id, total)
                    stream_data += bytes([opcode & 0xFF, subopcode & 0xFF,
                                          ce & 0xFF])
                    stream_data += processed[:bytes_to_send]
                else:
                    bytes_to_send = min(segment_size - 4 - 4, bytes_remaining)
                    stream_op = (StreamOpcode.END
                                 if bytes_to_send >= bytes_remaining
                                 else StreamOpcode.DATA)
                    stream_data = struct.pack("<ii", stream_id, send_offset)
                    stream_data += processed[send_offset:send_offset + bytes_to_send]
                self.send(Opcode.STREAM, stream_op, stream_data,
                          ContentEncoding.RAW)
                send_offset += bytes_to_send
            return

        plaintext = struct.pack("<IBBB", len(processed) + HEADER_SIZE - 4,
                                opcode & 0xFF, subopcode & 0xFF, ce & 0xFF)
        if processed:
            plaintext += processed
        self._send_frame(plaintext)

    # -- messages used by SyncSession / StateSync --------------------------
    def send_data(self, subopcode, text):
        if not isinstance(text, (bytes, bytearray)):
            text = str(text).encode("utf-8")
        self.send(Opcode.DATA, subopcode, bytes(text), ContentEncoding.GZIP)

    def send_json_data(self, subopcode, obj):
        self.send(Opcode.DATA, subopcode, json_dumps(obj).encode("utf-8"),
                  ContentEncoding.GZIP)

    # -- relay start -------------------------------------------------------
    def start_relayed_channel(self, public_key_b64, app_id=APP_ID,
                              pairing_code=None, timeout=30.0):
        key = canon_key(public_key_b64)
        request_id = self._generate_request_id()
        channel = ChannelRelayed(self, self._local_priv, key, initiator=True)
        if self._on_new_channel:
            self._on_new_channel(self, channel)
        waiter = _Waiter()
        with self._pending_lock:
            self._pending_channels[request_id] = (channel, waiter)
        try:
            channel.send_request_transport(request_id, key, app_id,
                                           pairing_code)
        except Exception as exc:
            with self._pending_lock:
                self._pending_channels.pop(request_id, None)
            try:
                channel.close()
            except Exception:
                pass
            raise
        try:
            return waiter.wait(timeout)
        except Exception:
            with self._pending_lock:
                self._pending_channels.pop(request_id, None)
            try:
                channel.close()
            except Exception:
                pass
            raise

    # -- connection info ---------------------------------------------------
    def publish_connection_information(self, authorized_keys, port,
                                       allow_local_direct=True,
                                       allow_remote_direct=False,
                                       allow_remote_hole_punched=False,
                                       allow_remote_relayed=True):
        if len(authorized_keys) > 255:
            raise ValueError("Number of authorized keys exceeds 255")
        ips4, ips6 = _local_ipv4_ipv6()
        device_name = getattr(self, "device_name", None)
        if not device_name:
            try:
                from ..kodiutils import get_setting
                device_name = get_setting("sync_device_name", "Kodi") or "Kodi"
            except Exception:
                device_name = "Kodi"
        name_bytes = str(device_name).encode("utf-8")[:255]
        blob = bytearray()
        blob += struct.pack("<H", int(port) & 0xFFFF)
        blob.append(len(name_bytes))
        blob += name_bytes
        blob.append(len(ips4) & 0xFF)
        for ip in ips4:
            try:
                blob += socket.inet_aton(ip)
            except OSError:
                pass
        blob.append(len(ips6) & 0xFF)
        for ip in ips6:
            try:
                blob += socket.inet_pton(socket.AF_INET6, ip)
            except OSError:
                pass
        blob.append(1 if allow_local_direct else 0)
        blob.append(1 if allow_remote_direct else 0)
        blob.append(1 if allow_remote_hole_punched else 0)
        blob.append(1 if allow_remote_relayed else 0)

        out = bytearray()
        out.append(len(authorized_keys) & 0xFF)
        for key in authorized_keys:
            key_bytes = unb64(key)
            if len(key_bytes) != 32:
                raise ValueError("Public key must be 32 bytes")
            h = noise.initiate_n(b"", key_bytes)
            handshake_msg, transport = h.write_message(b"")
            ciphertext = transport.write_message(bytes(blob))
            out += key_bytes
            out += handshake_msg
            out += struct.pack("<i", len(ciphertext))
            out += ciphertext
        self.send(Opcode.NOTIFY, NotifyOpcode.CONNECTION_INFO, bytes(out),
                  ContentEncoding.RAW)

    def request_connection_info(self, public_key_b64, timeout=30.0):
        request_id = self._generate_request_id()
        key_bytes = unb64(public_key_b64)
        if len(key_bytes) != 32:
            raise ValueError("Public key must be 32 bytes")
        waiter = _Waiter()
        with self._pending_lock:
            self._pending[request_id] = ("conninfo", waiter)
        packet = struct.pack("<i", request_id) + key_bytes
        try:
            self.send(Opcode.REQUEST, RequestOpcode.CONNECTION_INFO, packet,
                      ContentEncoding.RAW)
        except Exception:
            self._pop_waiter(request_id)
            raise
        return waiter.wait(timeout)

    def request_bulk_connection_info(self, public_keys, timeout=30.0):
        request_id = self._generate_request_id()
        packet = struct.pack("<i", request_id)
        packet += bytes([len(public_keys) & 0xFF])
        for pk in public_keys:
            raw = unb64(pk)
            if len(raw) != 32:
                raise ValueError("Invalid public key length for %s" % pk)
            packet += raw
        waiter = _Waiter()
        with self._pending_lock:
            self._pending[request_id] = ("bulkconninfo", waiter)
        try:
            self.send(Opcode.REQUEST, RequestOpcode.BULK_CONNECTION_INFO,
                      packet, ContentEncoding.RAW)
        except Exception:
            self._pop_waiter(request_id)
            raise
        return waiter.wait(timeout)

    # -- records -----------------------------------------------------------
    def publish_records(self, consumer_public_keys, key, data,
                        content_encoding=None, timeout=30.0):
        key_bytes = key.encode("utf-8") if isinstance(key, str) else bytes(key)
        if not key or len(key_bytes) > 32:
            raise ValueError("Key must be 1-32 bytes")
        if not consumer_public_keys:
            raise ValueError("At least one consumer required")
        request_id = self._generate_request_id()
        waiter = _Waiter()
        with self._pending_lock:
            self._pending[request_id] = ("publish", waiter)
        try:
            max_plaintext = 65535
            handshake_size = 48
            tag_size = 16
            data = bytes(data)
            chunk_count = (len(data) + max_plaintext - 1) // max_plaintext
            blob_size = handshake_size
            offset = 0
            for _ in range(chunk_count):
                chunk_size = min(max_plaintext, len(data) - offset)
                blob_size += 4 + chunk_size + tag_size
                offset += chunk_size
            packet = bytearray()
            packet += struct.pack("<i", request_id)
            packet.append(len(key_bytes))
            packet += key_bytes
            packet.append(len(consumer_public_keys) & 0xFF)
            for consumer in consumer_public_keys:
                consumer_bytes = unb64(consumer)
                if len(consumer_bytes) != 32:
                    raise ValueError("Consumer public key must be 32 bytes")
                packet += consumer_bytes
                h = noise.initiate_n(b"", consumer_bytes)
                handshake_msg, transport = h.write_message(b"")
                packet += struct.pack("<i", blob_size)
                packet += handshake_msg
                offset = 0
                for _ in range(chunk_count):
                    chunk_size = min(max_plaintext, len(data) - offset)
                    plaintext = data[offset:offset + chunk_size]
                    ciphertext = transport.write_message(plaintext)
                    packet += struct.pack("<i", len(ciphertext))
                    packet += ciphertext
                    offset += chunk_size
            self.send(Opcode.REQUEST, RequestOpcode.BULK_PUBLISH_RECORD,
                      bytes(packet), content_encoding)
        except Exception:
            self._pop_waiter(request_id)
            raise
        return waiter.wait(timeout)

    def get_record(self, publisher_public_key, key, timeout=30.0):
        if not key or len(key.encode("utf-8")) > 32:
            raise ValueError("Key must be 1-32 bytes")
        request_id = self._generate_request_id()
        publisher_bytes = unb64(publisher_public_key)
        if len(publisher_bytes) != 32:
            raise ValueError("Publisher public key must be 32 bytes")
        key_bytes = key.encode("utf-8")
        waiter = _Waiter()
        with self._pending_lock:
            self._pending[request_id] = ("get", waiter)
        packet = struct.pack("<i", request_id) + publisher_bytes
        packet += bytes([len(key_bytes)]) + key_bytes
        try:
            self.send(Opcode.REQUEST, RequestOpcode.GET_RECORD, packet,
                      ContentEncoding.RAW)
        except Exception:
            self._pop_waiter(request_id)
            raise
        return waiter.wait(timeout)

    def get_records(self, publisher_public_keys, key, timeout=30.0):
        if not key or len(key.encode("utf-8")) > 32:
            raise ValueError("Key must be 1-32 bytes")
        if not publisher_public_keys:
            return {}
        request_id = self._generate_request_id()
        key_bytes = key.encode("utf-8")
        waiter = _Waiter()
        with self._pending_lock:
            self._pending[request_id] = ("bulkget", waiter)
        packet = struct.pack("<i", request_id)
        packet += bytes([len(key_bytes)]) + key_bytes
        packet += bytes([len(publisher_public_keys) & 0xFF])
        for publisher in publisher_public_keys:
            raw = unb64(publisher)
            if len(raw) != 32:
                raise ValueError("Publisher public key must be 32 bytes")
            packet += raw
        try:
            self.send(Opcode.REQUEST, RequestOpcode.BULK_GET_RECORD, packet,
                      ContentEncoding.RAW)
        except Exception:
            self._pop_waiter(request_id)
            raise
        return waiter.wait(timeout)

    def delete_records(self, publisher_public_key, consumer_public_key,
                       keys, timeout=30.0):
        key_bytes_list = [k.encode("utf-8") if isinstance(k, str) else bytes(k)
                          for k in keys]
        if any(len(k) > 32 for k in key_bytes_list):
            raise ValueError("Keys must be at most 32 bytes")
        request_id = self._generate_request_id()
        publisher_bytes = unb64(publisher_public_key)
        consumer_bytes = unb64(consumer_public_key)
        if len(publisher_bytes) != 32 or len(consumer_bytes) != 32:
            raise ValueError("Public keys must be 32 bytes")
        waiter = _Waiter()
        with self._pending_lock:
            self._pending[request_id] = ("delete", waiter)
        packet = struct.pack("<i", request_id) + publisher_bytes + consumer_bytes
        packet += bytes([len(keys) & 0xFF])
        for kb in key_bytes_list:
            packet += bytes([len(kb)]) + kb
        try:
            self.send(Opcode.REQUEST, RequestOpcode.BULK_DELETE_RECORD, packet,
                      ContentEncoding.RAW)
        except Exception:
            self._pop_waiter(request_id)
            raise
        return waiter.wait(timeout)

    def list_record_keys(self, publisher_public_key, consumer_public_key,
                         timeout=30.0):
        request_id = self._generate_request_id()
        publisher_bytes = unb64(publisher_public_key)
        consumer_bytes = unb64(consumer_public_key)
        if len(publisher_bytes) != 32 or len(consumer_bytes) != 32:
            raise ValueError("Public keys must be 32 bytes")
        waiter = _Waiter()
        with self._pending_lock:
            self._pending[request_id] = ("listkeys", waiter)
        packet = struct.pack("<i", request_id) + publisher_bytes + consumer_bytes
        try:
            self.send(Opcode.REQUEST, RequestOpcode.LIST_RECORD_KEYS, packet,
                      ContentEncoding.RAW)
        except Exception:
            self._pop_waiter(request_id)
            raise
        return waiter.wait(timeout)


class SyncSession(object):
    """A logical paired device, backed by one or more transport channels."""

    def __init__(self, remote_public_key, on_authorized=None,
                 on_unauthorized=None, on_connected_changed=None,
                 on_close=None, data_handler=None, remote_device_name=None,
                 device_name="Kodi"):
        self.remote_public_key = canon_key(remote_public_key)
        self._on_authorized = on_authorized
        self._on_unauthorized = on_unauthorized
        self._on_connected_changed = on_connected_changed
        self._on_close = on_close
        self._data_handler = data_handler
        self.remote_device_name = remote_device_name
        self.device_name = device_name
        self._channels = []
        self._snapshot = []
        self._lock = threading.RLock()
        self._authorized = False
        self._remote_authorized = False
        self._was_authorized = False
        self._id = str(uuid.uuid4())
        self._remote_id = None
        self._last_authorized_remote_id = None
        self._connected = False

    @property
    def display_name(self):
        return self.remote_device_name or self.remote_public_key

    @property
    def connected(self):
        return self._connected

    @connected.setter
    def connected(self, value):
        value = bool(value)
        if self._connected != value:
            self._connected = value
            if self._on_connected_changed:
                try:
                    self._on_connected_changed(self, value)
                except Exception:
                    pass

    @property
    def transport(self):
        with self._lock:
            channels = list(self._channels)
        for ch in channels:
            if isinstance(ch, ChannelSocket):
                return ch.session.transport
            if isinstance(ch, ChannelRelayed):
                return ch._transport
        return None

    @property
    def local_public_key(self):
        with self._lock:
            channels = list(self._channels)
        for ch in channels:
            if isinstance(ch, ChannelSocket):
                return ch.session.local_public_key
        return None

    @property
    def link_type(self):
        result = LinkType.NONE
        with self._lock:
            for ch in self._channels:
                if ch.link_type == LinkType.DIRECT:
                    return LinkType.DIRECT
                if ch.link_type == LinkType.RELAYED:
                    result = LinkType.RELAYED
        return result

    @property
    def is_authorized(self):
        return self._authorized and self._remote_authorized

    def _link_rank(self, channel):
        return 0 if channel.link_type == LinkType.DIRECT else 1

    def add_channel(self, channel):
        if canon_key(channel.remote_public_key) != self.remote_public_key:
            raise ValueError("Public key of session must match channel")
        with self._lock:
            self._channels.append(channel)
            self._channels.sort(key=self._link_rank)
            self._snapshot = list(self._channels)
            self.connected = len(self._channels) > 0
        channel.authorizable = self
        channel.sync_session = self

    def remove_channel(self, channel):
        with self._lock:
            if channel in self._channels:
                self._channels.remove(channel)
            self._snapshot = list(self._channels)
            self.connected = len(self._channels) > 0

    def authorize(self):
        id_bytes = self._id.encode("utf-8")
        name_bytes = str(self.device_name or "Kodi").encode("utf-8")[:64]
        payload = bytes([len(id_bytes)]) + id_bytes
        payload += bytes([len(name_bytes)]) + name_bytes
        _log("SyncSession: sent AUTHORIZED with session id %s" % self._id, "debug")
        self.send(Opcode.NOTIFY, NotifyOpcode.AUTHORIZED, payload)
        self._authorized = True
        self._check_authorized()

    def unauthorize(self):
        try:
            self.send(Opcode.NOTIFY, NotifyOpcode.UNAUTHORIZED)
        except Exception:
            pass

    def _check_authorized(self):
        if self.is_authorized:
            is_newly = not self._was_authorized
            is_new_session = self._last_authorized_remote_id != self._remote_id
            _log("SyncSession onAuthorized (newly=%s, new_session=%s)"
                 % (is_newly, is_new_session), "info")
            self._was_authorized = True
            self._last_authorized_remote_id = self._remote_id
            if self._on_authorized:
                try:
                    self._on_authorized(self, is_newly, is_new_session)
                except Exception as exc:
                    _log("SyncSession on_authorized failed: %s" % exc, "warning")

    def close(self):
        with self._lock:
            to_close = list(self._channels)
            self._channels = []
            self._snapshot = []
            self.connected = False
        for ch in to_close:
            try:
                ch.close()
            except Exception:
                pass
        if self._on_close:
            try:
                self._on_close(self)
            except Exception:
                pass

    def handle_packet(self, opcode, subopcode, data):
        try:
            if opcode == Opcode.NOTIFY:
                if subopcode == NotifyOpcode.AUTHORIZED:
                    if len(data) < 2:
                        raise ValueError("AUTHORIZED payload too short")
                    id_len = data[0]
                    if id_len > 64:
                        raise ValueError("Id should always be smaller than 64 bytes")
                    id_bytes = data[1:1 + id_len]
                    name_len = data[1 + id_len]
                    if name_len > 64:
                        raise ValueError("Name should always be smaller than 64 bytes")
                    name_bytes = data[2 + id_len:2 + id_len + name_len]
                    self._remote_id = str(uuid.UUID(id_bytes.decode("utf-8")))
                    self.remote_device_name = name_bytes.decode("utf-8", "replace")
                    self._remote_authorized = True
                    _log("SyncSession: received AUTHORIZED id=%s name=%r"
                         % (self._remote_id, self.remote_device_name), "info")
                    self._check_authorized()
                    return
                if subopcode == NotifyOpcode.UNAUTHORIZED:
                    self._remote_authorized = False
                    self._remote_id = None
                    self.remote_device_name = None
                    self._last_authorized_remote_id = None
                    if self._on_unauthorized:
                        self._on_unauthorized(self)
                    return
            if not self.is_authorized:
                return
            if opcode != Opcode.DATA:
                _log("SyncSession: unknown opcode %s/%s" % (opcode, subopcode),
                     "debug")
                return
            if self._data_handler:
                self._data_handler(self, opcode, subopcode, data)
        except Exception as exc:
            _log("SyncSession: failed to handle packet %s: %s" % (opcode, exc),
                 "warning")

    def send(self, opcode, subopcode=0, data=None, content_encoding=None):
        with self._lock:
            channels = list(self._snapshot)
        if not channels:
            _log("SyncSession: packet not sent, no connected sockets", "debug")
            return
        sent = False
        for channel in channels:
            try:
                channel.send(opcode, subopcode, data, content_encoding)
                sent = True
                break
            except Exception as exc:
                _log("SyncSession: send failed, closing channel: %s" % exc, "debug")
                try:
                    channel.close()
                except Exception:
                    pass
                self.remove_channel(channel)
        if not sent:
            raise RuntimeError("Packet was not sent (opcode=%s sub=%s): no channels"
                               % (opcode, subopcode))

    def send_data(self, subopcode, text):
        if not isinstance(text, (bytes, bytearray)):
            text = str(text).encode("utf-8")
        self.send(Opcode.DATA, subopcode, bytes(text), ContentEncoding.GZIP)

    def send_json_data(self, subopcode, obj):
        self.send(Opcode.DATA, subopcode, json_dumps(obj).encode("utf-8"),
                  ContentEncoding.GZIP)
