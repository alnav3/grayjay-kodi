# -*- coding: utf-8 -*-
"""Wire opcodes matching Grayjay Android's sync/internal/Opcode.kt.

All integers on the wire are little-endian unless noted otherwise.
"""


class Opcode:
    PING = 0
    PONG = 1
    NOTIFY = 2
    STREAM = 3
    DATA = 4
    REQUEST = 5
    RESPONSE = 6
    RELAY = 7


class NotifyOpcode:
    AUTHORIZED = 0
    UNAUTHORIZED = 1
    CONNECTION_INFO = 2
    DEVICE_TOKEN = 3
    SET_NOTIFICATION_ALLOW_LIST = 4
    PUSH_NOTIFICATION = 5


class StreamOpcode:
    START = 0
    DATA = 1
    END = 2


class RequestOpcode:
    CONNECTION_INFO = 0
    TRANSPORT = 1
    TRANSPORT_RELAYED = 2
    PUBLISH_RECORD = 3
    DELETE_RECORD = 4
    LIST_RECORD_KEYS = 5
    GET_RECORD = 6
    BULK_PUBLISH_RECORD = 7
    BULK_GET_RECORD = 8
    BULK_CONNECTION_INFO = 9
    BULK_DELETE_RECORD = 10


class ResponseOpcode:
    CONNECTION_INFO = 0
    TRANSPORT = 1
    TRANSPORT_RELAYED = 2
    PUBLISH_RECORD = 3
    DELETE_RECORD = 4
    LIST_RECORD_KEYS = 5
    GET_RECORD = 6
    BULK_PUBLISH_RECORD = 7
    BULK_GET_RECORD = 8
    BULK_CONNECTION_INFO = 9
    BULK_DELETE_RECORD = 10


class RelayOpcode:
    DATA = 0
    RELAYED_DATA = 1
    ERROR = 2
    RELAYED_ERROR = 3
    RELAY_ERROR = 4


class ContentEncoding:
    RAW = 0
    GZIP = 1


class SyncErrorCode:
    CONNECTION_CLOSED = 1
    NOT_FOUND = 2


class GJSyncOpcodes:
    send_to_devices = 101
    sync_state_exchange = 150
    sync_export = 201
    sync_subscriptions = 202
    sync_history = 203
    sync_subscription_groups = 204
    sync_playlists = 205
    sync_watch_later = 206
    sync_plugin_credentials = 207


class GJSyncOpcode:
    """Backwards-compatible aliases for the old master-branch module."""

    SEND_TO_DEVICES = GJSyncOpcodes.send_to_devices
    SYNC_STATE_EXCHANGE = GJSyncOpcodes.sync_state_exchange
    SYNC_EXPORT = GJSyncOpcodes.sync_export
    SYNC_SUBSCRIPTIONS = GJSyncOpcodes.sync_subscriptions
    SYNC_HISTORY = GJSyncOpcodes.sync_history
    SYNC_SUBSCRIPTION_GROUPS = GJSyncOpcodes.sync_subscription_groups
    SYNC_PLAYLISTS = GJSyncOpcodes.sync_playlists
    SYNC_WATCH_LATER = GJSyncOpcodes.sync_watch_later
    SYNC_PLUGIN_CREDENTIALS = GJSyncOpcodes.sync_plugin_credentials


# Android's SyncService constants.
APP_ID = 0x534A5247  # "GRJS"
SERVICE_NAME = "_gsync._tcp"
RELAY_SERVER = "relay.grayjay.app"
RELAY_PORT = 9000
RELAY_PUBLIC_KEY = "xGbHRzDOvE6plRbQaFgSen82eijF+gxS0yeUaeEErkw="


class LinkType:
    NONE = "None"
    DIRECT = "Direct"
    RELAYED = "Relayed"
