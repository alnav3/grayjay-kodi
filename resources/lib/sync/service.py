# -*- coding: utf-8 -*-
"""SyncService: Android-compatible direct + relay sync transport.

Ports ``SyncService.kt`` from Grayjay Android:

  * persistent X25519 identity + pairing code
  * authorized-device database
  * LAN TCP listener (Noise IK responder)
  * persistent relay connection to relay.grayjay.app:9000 (Noise IK
    initiator with the relay public key)
  * publishes connection information and connects to paired devices directly
    or through relayed channels
  * reconnect-by-last-address loop
"""
import base64
import json
import os
import socket
import struct
import threading
import time

from ..kodiutils import profile_path, get_setting, set_setting, log, notify
from . import noise, session as sync_session
from . import state as sync_state
from .crypto import x25519
from .opcodes import (APP_ID, LinkType, RELAY_PORT, RELAY_PUBLIC_KEY,
                      RELAY_SERVER, SERVICE_NAME)
from .session import (ChannelRelayed, ChannelSocket, SyncSession,
                      SyncSocketSession)
from .util import (atomic_write_json, b64, canon_key, now_seconds, read_json,
                   unb64)


DEFAULT_PORT = 12315
RELAY_PORT = RELAY_PORT
RELAY_SERVER = RELAY_SERVER
RELAY_PUBLIC_KEY = RELAY_PUBLIC_KEY
APP_ID = APP_ID


class _AlwaysAuthorized(object):
    is_authorized = True


def _local_ips():
    """Non-loopback IPv4 addresses for the pairing URL (Android sync does IPv4)."""
    addrs = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in addrs:
                addrs.append(ip)
    except OSError:
        pass
    if not addrs:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127."):
                    addrs.append(ip)
            finally:
                s.close()
        except OSError:
            pass
    if not addrs:
        addrs = ["127.0.0.1"]
    return addrs


def _generate_pairing_code():
    import secrets
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(8))


class SyncService(object):
    def __init__(self, relay_server=None, relay_port=None, app_id=None):
        self.local_priv = None
        self.local_pub = None
        self.pairing_code = None
        self._relay_server_override = relay_server
        self._relay_port_override = relay_port
        self._app_id = APP_ID if app_id is None else app_id

        self.listener_sock = None
        self.listener_thread = None
        self._listener_active = False
        self._lock = threading.RLock()
        self._authorized_callbacks = []
        self._sessions = {}
        self._sessions_lock = threading.RLock()
        self._pending_last_addr = {}
        self._relay_session = None
        self._relay_thread = None
        self.relay_connected = False
        self.server_socket_started = False
        self.server_socket_failed_to_start = False
        self.authorize_prompt = None
        self._stop_event = threading.Event()
        self._started = False
        self._active = False
        self._threads = []
        self._state_lock = threading.RLock()

    # -- paths / persistence ----------------------------------------------
    def _sync_dir(self):
        d = os.path.join(profile_path(), "sync")
        if not os.path.isdir(d):
            os.makedirs(d)
        return d

    def _keypair_path(self):
        return os.path.join(self._sync_dir(), "keypair.json")

    def _pairing_code_path(self):
        return os.path.join(self._sync_dir(), "pairing_code.txt")

    def _auth_path(self):
        return os.path.join(self._sync_dir(), "authorized_devices.json")

    def _load_or_create_keypair(self):
        p = self._keypair_path()
        if os.path.isfile(p):
            try:
                kp = read_json(p, {}) or {}
                priv = unb64(kp.get("private_key") or kp.get("privateKey"))
                pub = unb64(kp.get("public_key") or kp.get("publicKey"))
                if len(priv) == 32:
                    if len(pub) != 32:
                        pub = x25519.x25519(priv, b"\x09" + b"\x00" * 31)
                    return priv, pub
                log("sync keypair corrupt; regenerating", "warning")
            except Exception as exc:
                log("sync keypair load failed: %s" % exc, "warning")
        priv, pub = x25519.generate_keypair()
        try:
            atomic_write_json(p, {
                "private_key": b64(priv),
                "public_key": b64(pub),
                "version": 1,
            })
        except Exception as exc:
            log("sync keypair save failed: %s" % exc, "warning")
        log("generated sync keypair (pk=%s...)" % b64(pub)[:8], "info")
        return bytes(priv), bytes(pub)

    def _load_or_create_pairing_code(self):
        p = self._pairing_code_path()
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    code = fh.read().strip()
                if code:
                    return code
            except OSError:
                pass
        code = _generate_pairing_code()
        try:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
        except OSError as exc:
            log("sync pairing code save failed: %s" % exc, "warning")
        return code

    def _ensure_prepared(self):
        if self.local_priv is None or self.local_pub is None:
            self.local_priv, self.local_pub = self._load_or_create_keypair()
        if self.pairing_code is None:
            self.pairing_code = self._load_or_create_pairing_code()

    def _load_authorized(self):
        p = self._auth_path()
        raw = read_json(p, {})
        if not isinstance(raw, dict):
            raw = {}
        out = {}
        for key, value in raw.items():
            ck = canon_key(key)
            if isinstance(value, dict):
                entry = dict(value)
            else:
                entry = {"name": "(pending)", "last_address": "", "added_at": 0}
            out[ck] = entry
        return out

    def _save_authorized(self, devs):
        try:
            atomic_write_json(self._auth_path(), devs, indent=2)
        except Exception as exc:
            log("sync authorized save failed: %s" % exc, "warning")

    # -- public identity properties ---------------------------------------
    @property
    def public_key_b64(self):
        if self.local_pub is None:
            return None
        return b64(self.local_pub)

    @property
    def listener_port(self):
        try:
            return int(get_setting("sync_port", str(DEFAULT_PORT)) or DEFAULT_PORT)
        except (TypeError, ValueError):
            return DEFAULT_PORT

    @property
    def device_name(self):
        return get_setting("sync_device_name", "Kodi") or "Kodi"

    @property
    def is_listener_active(self):
        return bool(self._listener_active and self.server_socket_started)

    @property
    def is_running(self):
        return self.local_priv is not None and self.pairing_code is not None

    # -- settings ----------------------------------------------------------
    def _bool_setting(self, key, default="true"):
        try:
            return str(get_setting(key, default)).strip().lower() in (
                "true", "1", "yes", "on")
        except Exception:
            return default == "true"

    def _relay_enabled(self):
        return self._bool_setting("sync_relay_enabled", "true")

    def _pair_through_relay(self):
        return self._bool_setting("sync_pair_through_relay", "true")

    def _connect_through_relay(self):
        return self._bool_setting("sync_connect_through_relay", "true")

    def _relay_handshake_allowed(self):
        return self._bool_setting("sync_connect_through_relay", "true")

    def _relay_connect_direct(self):
        return self._bool_setting("sync_connect_local_direct", "true")

    def _relay_connect_relayed(self):
        return self._bool_setting("sync_connect_through_relay", "true")

    def _connect_last(self):
        return self._bool_setting("sync_connect_last", "true")

    def _local_connections_enabled(self):
        return self._bool_setting("sync_local_connections", "true")

    def _relay_host_port(self):
        host = (self._relay_server_override or
                get_setting("sync_relay_server", "") or RELAY_SERVER).strip()
        port = self._relay_port_override
        if port is None:
            try:
                port = int(get_setting("sync_relay_port", str(RELAY_PORT))
                           or RELAY_PORT)
            except (TypeError, ValueError):
                port = RELAY_PORT
        if host.startswith(("http://", "https://")):
            host = host.split("://", 1)[1]
        if ":" in host and not host.startswith("["):
            maybe_host, maybe_port = host.rsplit(":", 1)
            if maybe_port.isdigit():
                host, port = maybe_host, int(maybe_port)
        if host.startswith("[") and "]" in host:
            host = host[1:host.index("]")]
        return host, int(port)

    # -- pairing URL -------------------------------------------------------
    def get_pairing_url(self):
        self._ensure_prepared()
        info = {
            "publicKey": self.public_key_b64,
            "addresses": _local_ips(),
            "port": self.listener_port,
            "pairingCode": self.pairing_code,
        }
        body = json.dumps(info, separators=(",", ":")).encode("utf-8")
        return ("grayjay://sync/" +
                base64.urlsafe_b64encode(body).decode("ascii").rstrip("="))

    def parse_pairing_url(self, url):
        if not url or not isinstance(url, str):
            return None
        url = url.strip()
        if not url.startswith("grayjay://sync/"):
            return None
        try:
            encoded = url[len("grayjay://sync/"):]
            encoded += "=" * ((4 - len(encoded) % 4) % 4)
            raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
            info = json.loads(raw.decode("utf-8"))
            return info if isinstance(info, dict) else None
        except Exception as exc:
            log("parse_pairing_url failed: %s" % exc, "warning")
            return None

    # -- authorized device management -------------------------------------
    def is_authorized(self, public_key):
        return canon_key(public_key) in self._load_authorized()

    def list_authorized(self):
        return self._load_authorized()

    def get_all_authorized_devices(self):
        return list(self._load_authorized().keys())

    def get_authorized_device_count(self):
        return len(self._load_authorized())

    def add_authorized_device(self, public_key, name=None, address=None,
                              port=None):
        key = canon_key(public_key)
        devs = self._load_authorized()
        entry = devs.get(key) or {
            "name": "(pending)", "last_address": "",
            "added_at": now_seconds(),
        }
        if name:
            entry["name"] = name
        if address:
            entry["last_address"] = address
        if port:
            entry["last_port"] = int(port)
        devs[key] = entry
        self._save_authorized(devs)

    def get_cached_name(self, public_key):
        key = canon_key(public_key)
        entry = self._load_authorized().get(key) or {}
        if entry.get("name") and entry.get("name") != "(pending)":
            return entry.get("name")
        sess = self.get_session(key)
        if sess and sess.remote_device_name:
            return sess.remote_device_name
        return entry.get("name")

    def rename_device(self, public_key, name):
        key = canon_key(public_key)
        devs = self._load_authorized()
        if key in devs and name:
            devs[key]["name"] = name
            self._save_authorized(devs)
            return True
        return False

    def get_last_address(self, public_key):
        return (self._load_authorized().get(canon_key(public_key)) or {}).get(
            "last_address") or ""

    def remove_authorized(self, public_key):
        key = canon_key(public_key)
        devs = self._load_authorized()
        devs.pop(key, None)
        self._save_authorized(devs)
        sess = self.get_session(key)
        if sess is not None:
            try:
                sess.unauthorize()
            except Exception:
                pass
            try:
                sess.close()
            except Exception:
                pass
        with self._sessions_lock:
            self._sessions.pop(key, None)

    # -- session management ------------------------------------------------
    def on_authorized(self, callback):
        self._authorized_callbacks.append(callback)

    def get_session(self, public_key):
        with self._sessions_lock:
            return self._sessions.get(canon_key(public_key))

    def get_sessions(self):
        with self._sessions_lock:
            return list(self._sessions.values())

    def get_authorized_sessions(self):
        return [s for s in self.get_sessions() if s.is_authorized]

    def remove_session(self, public_key):
        with self._sessions_lock:
            self._sessions.pop(canon_key(public_key), None)

    def get_link_type(self, public_key):
        sess = self.get_session(public_key)
        return sess.link_type if sess else LinkType.NONE

    def is_connected(self, public_key):
        sess = self.get_session(public_key)
        return bool(sess and sess.connected)

    def _create_new_sync_session(self, remote_public_key, remote_device_name=None):
        key = canon_key(remote_public_key)

        def on_auth(sess, is_newly, is_new):
            self._on_session_authorized(sess, is_newly, is_new)

        def on_unauth(sess):
            log("sync: %s unauthorized" % key[:8], "info")

        def on_conn(sess, connected):
            log("sync: %s connected=%s" % (key[:8], connected), "debug")

        def on_close(sess):
            log("sync: %s session closed" % key[:8], "debug")
            self.remove_session(sess.remote_public_key)

        def on_data(sess, opcode, subopcode, data):
            sync_state.handle_data(sess, opcode, subopcode, data)

        return SyncSession(
            key,
            on_authorized=on_auth,
            on_unauthorized=on_unauth,
            on_connected_changed=on_conn,
            on_close=on_close,
            data_handler=on_data,
            remote_device_name=remote_device_name,
            device_name=self.device_name,
        )

    def _get_or_create_session(self, remote_public_key, remote_device_name=None):
        key = canon_key(remote_public_key)
        with self._sessions_lock:
            sess = self._sessions.get(key)
            if sess is None:
                dev_name = remote_device_name or self.get_cached_name(key)
                sess = self._create_new_sync_session(key, dev_name)
                self._sessions[key] = sess
            elif remote_device_name and not sess.remote_device_name:
                sess.remote_device_name = remote_device_name
            return sess

    def _on_session_authorized(self, sess, is_newly, is_new):
        if is_new:
            pending_addr = self._pending_last_addr.pop(sess.remote_public_key, None)
            name = sess.remote_device_name or self.get_cached_name(sess.remote_public_key)
            address = pending_addr
            if isinstance(pending_addr, tuple):
                address, port = pending_addr
                self.add_authorized_device(sess.remote_public_key, name=name,
                                           address=address, port=port)
            else:
                self.add_authorized_device(sess.remote_public_key, name=name,
                                           address=pending_addr)
        sync_state.on_session_authorized(self, sess, is_newly, is_new)
        for cb in list(self._authorized_callbacks):
            try:
                cb(sess)
            except Exception as exc:
                log("sync authorized callback failed: %s" % exc, "warning")

    # -- authorization decision -------------------------------------------
    def _is_handshake_allowed(self, link_type, sock_session, public_key,
                              pairing_code, app_id):
        key = canon_key(public_key)
        if key == canon_key(RELAY_PUBLIC_KEY):
            return True
        if self.is_authorized(key):
            if link_type == LinkType.RELAYED and not self._relay_handshake_allowed():
                return False
            return True
        if not self.pairing_code or not pairing_code:
            return False
        if link_type == LinkType.RELAYED and not self._pair_through_relay():
            return False
        return self.pairing_code == pairing_code

    def _handle_authorization(self, channel, is_responder):
        sync_sess = channel.sync_session
        if sync_sess is None:
            return
        remote_pub = channel.remote_public_key
        if is_responder:
            validated = (self.is_authorized(remote_pub) or
                         getattr(channel, "pairing_validated", False))
            if validated:
                if not self.is_authorized(remote_pub):
                    # Pairing code proven; remember the device right away so
                    # it survives even if the peer never sends the follow-up
                    # AUTHORIZED notification.
                    try:
                        self.add_authorized_device(
                            remote_pub,
                            name=sync_sess.remote_device_name or None)
                    except Exception:
                        pass
                try:
                    sync_sess.authorize()
                    log("sync: connection authorized for %s" % canon_key(remote_pub)[:8],
                        "info")
                except Exception as exc:
                    log("sync: authorize send failed: %s" % exc, "warning")
            else:
                prompt = self.authorize_prompt
                if prompt is None:
                    log("sync: %s unauthorized (no pairing code / not paired)"
                        % canon_key(remote_pub)[:8], "info")
                    try:
                        sync_sess.unauthorize()
                    except Exception:
                        pass
                    return

                def reply(allow):
                    try:
                        if allow:
                            sync_sess.authorize()
                        else:
                            sync_sess.unauthorize()
                            sync_sess.close()
                    except Exception as exc:
                        log("sync: authorize reply failed: %s" % exc, "warning")
                        try:
                            sync_sess.close()
                        except Exception:
                            pass

                try:
                    prompt(remote_pub, reply)
                except Exception as exc:
                    log("sync: authorize prompt failed: %s" % exc, "warning")
        else:
            try:
                sync_sess.authorize()
                log("sync: connection authorized for %s (initiator)"
                    % canon_key(remote_pub)[:8], "info")
            except Exception as exc:
                log("sync: initiator authorize send failed: %s" % exc, "warning")

    # -- socket session plumbing ------------------------------------------
    def _create_socket_session(self, sock, remote_address, is_responder):
        holder = {}
        channel_holder = {}

        def on_close(s):
            ch = channel_holder.get("channel")
            sess = holder.get("session")
            if sess is not None and ch is not None:
                try:
                    sess.remove_channel(ch)
                except Exception:
                    pass

        def on_data(s, opcode, subopcode, data):
            sess = holder.get("session")
            if sess is not None:
                sess.handle_packet(opcode, subopcode, data)

        def on_handshake_complete(s):
            remote_pub = s.remote_public_key
            if not remote_pub:
                s.stop()
                return
            key = canon_key(remote_pub)
            addr = getattr(s, "remote_address", "") or ""
            if isinstance(addr, tuple):
                addr = addr[0]
            if addr:
                self._pending_last_addr[key] = addr
            sess = self._get_or_create_session(key)
            holder["session"] = sess
            channel = ChannelSocket(s)
            channel.pairing_validated = bool(getattr(s, "pairing_code_present", None))
            channel.set_data_handler(
                lambda ch, op, sub, data, _sess=sess:
                    _sess.handle_packet(op, sub, data))
            channel_holder["channel"] = channel
            sess.add_channel(channel)
            log("sync: handshake complete with %s (responder=%s)"
                % (key[:8], is_responder), "info")
            self._handle_authorization(channel, is_responder)

        return SyncSocketSession(
            remote_address, self.local_priv, sock,
            on_close=on_close,
            on_handshake_complete=on_handshake_complete,
            on_data=on_data,
            is_handshake_allowed=self._is_handshake_allowed,
        )

    def _accept_connection(self, sock, addr):
        return self._handle_incoming(sock, addr)

    def _handle_incoming(self, sock, addr):
        remote_addr = addr[0] if isinstance(addr, (tuple, list)) else str(addr)
        try:
            sess = self._create_socket_session(sock, remote_addr, is_responder=True)
            sess.start_as_responder()
        except Exception as exc:
            log("sync: incoming connection setup failed: %s" % exc, "debug")
            try:
                sock.close()
            except OSError:
                pass

    # -- relay -------------------------------------------------------------
    def _on_relay_new_channel(self, relay_session, channel):
        remote_pub = channel.remote_public_key
        if not remote_pub:
            log("sync: relayed channel missing remote public key", "warning")
            return
        sess = self._get_or_create_session(remote_pub)
        sess.add_channel(channel)
        channel.set_data_handler(
            lambda ch, op, sub, data, _sess=sess:
                _sess.handle_packet(op, sub, data))
        channel.set_close_handler(
            lambda ch, _sess=sess: _sess.remove_channel(ch))
        log("sync: new relayed channel with %s" % canon_key(remote_pub)[:8],
            "info")

    def _on_relay_channel_established(self, relay_session, channel, is_responder):
        self._handle_authorization(channel, is_responder)

    def _relay_keepalive_loop(self, relay_session, closed_flag):
        log("sync: relay keepalive loop started", "debug")
        while self._active and not closed_flag[0] and self._relay_session is relay_session:
            try:
                authorized = self.get_all_authorized_devices()
                unconnected = []
                for key in authorized:
                    if self._relay_connect_direct():
                        if self.get_link_type(key) != LinkType.DIRECT:
                            unconnected.append(key)
                    else:
                        if not self.is_connected(key):
                            unconnected.append(key)
                relay_session.publish_connection_information(
                    unconnected,
                    self.listener_port,
                    self._relay_connect_direct(),
                    False,
                    False,
                    self._relay_connect_relayed(),
                )
                infos = relay_session.request_bulk_connection_info(
                    unconnected, timeout=15.0)
                for target_key, info in (infos or {}).items():
                    if not isinstance(info, dict):
                        continue
                    if (self.get_link_type(target_key) != LinkType.DIRECT and
                            info.get("allow_local_direct") and
                            self._relay_connect_direct()):
                        potential = [a for a in (info.get("ipv4_addresses") or [])
                                     if a != info.get("remote_ip")]
                        if potential:
                            port = int(info.get("port") or self.listener_port)
                            threading.Thread(
                                target=self._connect_direct_bg,
                                args=(potential, port, target_key, None, 10000),
                                name="sync-relay-direct", daemon=True).start()
                    if not self.is_connected(target_key) and \
                            info.get("allow_remote_relayed") and \
                            self._relay_connect_relayed():
                        try:
                            relay_session.start_relayed_channel(
                                target_key, self._app_id, None, timeout=15.0)
                        except Exception as exc:
                            log("sync: relayed connect to %s failed: %s"
                                % (canon_key(target_key)[:8], exc), "debug")
                # 15 second interval (interruptible)
                for _ in range(150):
                    if not self._active or closed_flag[0] or \
                            self._stop_event.is_set() or \
                            self._relay_session is not relay_session:
                        break
                    time.sleep(0.1)
            except Exception as exc:
                log("sync: relay keepalive failed: %s" % exc, "warning")
                try:
                    relay_session.stop()
                except Exception:
                    pass
                break

    def _relay_loop(self):
        backoffs = [1.0, 5.0, 10.0, 20.0]
        backoff_index = 0
        while self._active and not self._stop_event.is_set():
            if not self._relay_enabled():
                if self._stop_event.wait(1.0):
                    break
                continue
            host, port = self._relay_host_port()
            sock = None
            stop_loop = False
            try:
                log("sync: starting relay session to %s:%d" % (host, port), "info")
                self.relay_connected = False
                sock = socket.create_connection((host, port), timeout=15)
                if not self._active or self._stop_event.is_set():
                    try:
                        sock.close()
                    except OSError:
                        pass
                    sock = None
                    break
                try:
                    sock.settimeout(None)
                except OSError:
                    pass
                closed_flag = [False]
                holder = {}

                def on_close(s):
                    closed_flag[0] = True

                def on_handshake(s):
                    nonlocal backoff_index
                    backoff_index = 0
                    self.relay_connected = True
                    threading.Thread(
                        target=self._relay_keepalive_loop,
                        args=(s, closed_flag),
                        name="sync-relay-keepalive", daemon=True).start()

                def on_data_from_bytes(s, opcode, subopcode, data):
                    pass

                relay_session = SyncSocketSession(
                    host, self.local_priv, sock,
                    on_close=on_close,
                    on_handshake_complete=on_handshake,
                    on_data=on_data_from_bytes,
                    on_new_channel=self._on_relay_new_channel,
                    on_channel_established=self._on_relay_channel_established,
                    is_handshake_allowed=self._is_handshake_allowed,
                )
                relay_session.authorizable = _AlwaysAuthorized()
                relay_session.device_name = self.device_name
                holder["relay"] = relay_session
                self._relay_session = relay_session
                relay_session.run_as_initiator(RELAY_PUBLIC_KEY, self._app_id, None)
                log("sync: relay session ended", "info")
            except Exception as exc:
                log("sync: relay session failed: %s" % exc, "warning")
            finally:
                self.relay_connected = False
                sess = self._relay_session
                self._relay_session = None
                if sess is not None:
                    try:
                        sess.stop()
                    except Exception:
                        pass
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if not self._active or self._stop_event.is_set():
                break
            wait = backoffs[min(len(backoffs) - 1, backoff_index)]
            backoff_index += 1
            if self._stop_event.wait(wait):
                break

    # -- listener ----------------------------------------------------------
    def _bind_listener_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            port = self.listener_port
            sock.bind(("0.0.0.0", port))
            sock.listen(16)
            sock.settimeout(1.0)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
        self.listener_sock = sock
        self._listener_active = True
        self.server_socket_started = True
        self.server_socket_failed_to_start = False
        log("sync: listener on port %d" % port, "info")

    def _listener_loop(self):
        while self._active and not self._stop_event.is_set():
            try:
                self._bind_listener_socket()
            except Exception as exc:
                self.server_socket_started = False
                self.server_socket_failed_to_start = True
                self._listener_active = False
                self.listener_sock = None
                log("sync: listener bind failed on port %d: %s"
                    % (self.listener_port, exc), "error")
                if self._stop_event.wait(5.0):
                    break
                continue
            try:
                while self._active and not self._stop_event.is_set():
                    try:
                        sock, addr = self.listener_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    threading.Thread(target=self._handle_incoming,
                                     args=(sock, addr),
                                     name="sync-conn", daemon=True).start()
            except Exception as exc:
                log("sync: listener failed: %s" % exc, "warning")
            finally:
                self.server_socket_started = False
                try:
                    if self.listener_sock:
                        self.listener_sock.close()
                except OSError:
                    pass
                self.listener_sock = None
                self._listener_active = False
            if self._active and not self._stop_event.is_set():
                if self._stop_event.wait(5.0):
                    break

    # -- reconnect last known ---------------------------------------------
    def _reconnect_last_loop(self):
        last_attempts = {}
        while self._active and not self._stop_event.is_set():
            if self._connect_last():
                try:
                    devs = self._load_authorized()
                except Exception:
                    devs = {}
                now = time.time()
                for key, info in list(devs.items()):
                    if not isinstance(info, dict):
                        continue
                    addr = info.get("last_address")
                    if not addr:
                        continue
                    if self.get_link_type(key) == LinkType.DIRECT:
                        continue
                    if now - last_attempts.get(key, 0) < 30.0:
                        continue
                    last_attempts[key] = now
                    port = int(info.get("last_port") or self.listener_port)
                    threading.Thread(
                        target=self._connect_direct_bg,
                        args=([addr], port, key, None, 10000),
                        name="sync-reconnect", daemon=True).start()
            for _ in range(50):
                if not self._active or self._stop_event.is_set():
                    break
                time.sleep(0.1)

    # -- maintenance -------------------------------------------------------
    def _maintenance_loop(self):
        while self._active and not self._stop_event.is_set():
            try:
                sync_state.flush_outbox(self)
            except Exception as exc:
                log("sync: outbox flush failed: %s" % exc, "debug")
            if self._stop_event.wait(0.5):
                break

    # -- start / stop ------------------------------------------------------
    def start(self):
        with self._lock:
            self._ensure_prepared()
            if self._active:
                return
            self._active = True
            self._started = True
            self._stop_event.clear()
            self.server_socket_failed_to_start = False
            sync_state.set_active_service(self)
            self._threads = []
            if self._local_connections_enabled():
                t = threading.Thread(target=self._listener_loop,
                                     name="sync-listener", daemon=True)
                t.start()
                self._threads.append(t)
            if self._relay_enabled():
                t = threading.Thread(target=self._relay_loop,
                                     name="sync-relay", daemon=True)
                t.start()
                self._threads.append(t)
            if self._connect_last():
                t = threading.Thread(target=self._reconnect_last_loop,
                                     name="sync-reconnect-loop", daemon=True)
                t.start()
                self._threads.append(t)
            t = threading.Thread(target=self._maintenance_loop,
                                 name="sync-maintenance", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        with self._lock:
            if not self._active and not self._started:
                return
            self._active = False
            self._started = False
            self._listener_active = False
            self.server_socket_started = False
            self._stop_event.set()
            if self.listener_sock:
                try:
                    self.listener_sock.close()
                except OSError:
                    pass
            self.listener_sock = None
            relay = self._relay_session
            self._relay_session = None
            self.relay_connected = False
            if relay is not None:
                try:
                    relay.stop()
                except Exception:
                    pass
            for sess in list(self._sessions.values()):
                try:
                    sess.close()
                except Exception:
                    pass
            with self._sessions_lock:
                self._sessions.clear()
            if sync_state.get_active_service() is self:
                sync_state.set_active_service(None)

    # -- outbound connections ---------------------------------------------
    def _get_connected_socket(self, addresses, port, timeout_ms=10000):
        if isinstance(addresses, str):
            addresses = [addresses]
        addresses = [a for a in (addresses or []) if a]
        if not addresses:
            raise RuntimeError("No addresses to connect to")
        deadline = time.time() + max(timeout_ms, 1) / 1000.0
        last_err = None
        for addr in addresses:
            remaining = max(0.2, deadline - time.time())
            try:
                sock = socket.create_connection((addr, int(port)),
                                                timeout=remaining)
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                return sock
            except OSError as exc:
                last_err = exc
                if time.time() >= deadline:
                    break
        raise RuntimeError("Failed to connect: %s" % last_err)

    def _connect_direct_bg(self, addresses, port, public_key, pairing_code=None,
                           timeout_ms=10000, on_status_update=None):
        try:
            return self._connect_direct(addresses, port, public_key,
                                        pairing_code, timeout_ms,
                                        on_status_update)
        except Exception as exc:
            log("sync: direct connect to %s failed: %s"
                % (canon_key(public_key)[:8], exc), "debug")
            return None

    def _connect_direct(self, addresses, port, public_key, pairing_code=None,
                        timeout_ms=10000, on_status_update=None):
        key = canon_key(public_key)
        if on_status_update:
            try:
                on_status_update(None, "Connecting directly...")
            except Exception:
                pass
        sock = self._get_connected_socket(addresses, port, timeout_ms)
        peer_ip = ""
        try:
            peer_ip = sock.getpeername()[0]
        except Exception:
            pass
        try:
            sock.settimeout(None)
        except OSError:
            pass
        if peer_ip:
            self._pending_last_addr[key] = (peer_ip, int(port))
        raw_sess = self._create_socket_session(sock, peer_ip or "direct",
                                               is_responder=False)
        if on_status_update:
            try:
                on_status_update(None, "Handshaking...")
            except Exception:
                pass
        raw_sess.start_as_initiator(key, self._app_id,
                                    pairing_code if pairing_code else None)
        deadline = time.time() + max(timeout_ms, 1) / 1000.0
        while time.time() < deadline and not raw_sess._stopped:
            sync_sess = self.get_session(key)
            if sync_sess is not None and sync_sess.is_authorized and \
                    sync_sess.connected:
                return sync_sess
            time.sleep(0.05)
        try:
            raw_sess.stop()
        except Exception:
            pass
        if on_status_update:
            try:
                on_status_update(False, "Session not authorized.")
            except Exception:
                pass
        raise TimeoutError("Session not authorized")

    def connect_and_pair(self, info, post_auth_callback=None,
                         also_try_relayed=True, timeout_ms=10000):
        """Pair/connect using a parsed pairing URL dict (or raw URL string)."""
        self._ensure_prepared()
        if isinstance(info, str):
            info = self.parse_pairing_url(info)
        if not isinstance(info, dict):
            raise ValueError("invalid pairing info")
        pub_raw = (info.get("publicKey") or info.get("public_key") or
                   info.get("public_key_b64"))
        if not pub_raw:
            raise ValueError("pairing URL missing publicKey")
        key = canon_key(pub_raw)
        raw_key = unb64(key)
        if len(raw_key) != 32:
            raise ValueError("invalid publicKey in pairing URL")
        addresses = info.get("addresses") or []
        try:
            port = int(info.get("port") or self.listener_port)
        except (TypeError, ValueError):
            port = self.listener_port
        code = info.get("pairingCode", info.get("pairing_code"))
        if code == "":
            code = None

        deadline = time.time() + max(timeout_ms, 1000) / 1000.0 + 1.5
        attempts = []

        def try_relay():
            # Give the relay connection a short moment to finish its handshake.
            wait_until = min(deadline, time.time() + 3.0)
            rs = self._relay_session
            while rs is None and time.time() < wait_until and self._active:
                time.sleep(0.05)
                rs = self._relay_session
            if rs is None:
                return
            if not (also_try_relayed and self._relay_enabled() and
                    self._pair_through_relay()):
                return
            try:
                rs.start_relayed_channel(key, self._app_id, code,
                                         timeout=max(1.0, deadline - time.time()))
            except Exception as exc:
                log("sync: relayed pairing with %s failed: %s"
                    % (key[:8], exc), "debug")

        def try_direct():
            if not addresses:
                return
            self._connect_direct_bg(addresses, port, key, code, timeout_ms)

        if also_try_relayed and self._relay_enabled() and self._pair_through_relay():
            t = threading.Thread(target=try_relay, name="sync-pair-relay",
                                 daemon=True)
            t.start()
            attempts.append(t)
        if addresses:
            t = threading.Thread(target=try_direct, name="sync-pair-direct",
                                 daemon=True)
            t.start()
            attempts.append(t)

        while time.time() < deadline:
            sess = self.get_session(key)
            if sess is not None and sess.is_authorized and sess.connected:
                if post_auth_callback:
                    try:
                        post_auth_callback(sess)
                    except Exception as exc:
                        log("sync post-auth callback failed: %s" % exc, "warning")
                return sess
            time.sleep(0.05)
        raise RuntimeError("Failed to connect")

    def connect(self, addresses, port, public_key, pairing_code=None,
                on_status_update=None, timeout_ms=10000):
        """Direct-only connect (kept for API parity with Android)."""
        self._ensure_prepared()
        return self._connect_direct(addresses, port, public_key,
                                    pairing_code, timeout_ms, on_status_update)

    # -- manual sync -------------------------------------------------------
    def sync_now(self, public_key=None):
        self._ensure_prepared()
        if public_key is not None:
            sess = self.get_session(public_key)
            if sess is None or not sess.is_authorized:
                info = self._load_authorized().get(canon_key(public_key))
                if not info or not info.get("last_address"):
                    raise RuntimeError("No connection to that device")
                info = dict(info)
                info.setdefault("publicKey", canon_key(public_key))
                info.setdefault("pairingCode", "")
                return self.connect_and_pair(info, timeout_ms=10000)
            sync_state.check_for_sync(sess)
            return sess
        sessions = self.get_authorized_sessions()
        if not sessions:
            raise RuntimeError("No active sync sessions")
        for sess in sessions:
            try:
                sync_state.check_for_sync(sess)
            except Exception as exc:
                log("sync: sync_now failed for %s: %s"
                    % (sess.remote_public_key[:8], exc), "warning")
        return sessions

    # -- status helper -----------------------------------------------------
    def status(self):
        return {
            "running": self._active,
            "listener_active": self.is_listener_active,
            "server_failed": self.server_socket_failed_to_start,
            "relay_connected": bool(self.relay_connected),
            "relay_enabled": self._relay_enabled(),
            "public_key": self.public_key_b64,
            "pairing_code": self.pairing_code,
            "pairing_url": self.get_pairing_url() if self.is_running else None,
            "device_name": self.device_name,
            "devices": [
                {
                    "public_key": k,
                    "name": v.get("name"),
                    "connected": self.is_connected(k),
                    "authorized": True,
                    "link_type": self.get_link_type(k),
                }
                for k, v in self._load_authorized().items()
            ],
        }
