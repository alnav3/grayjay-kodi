# -*- coding: utf-8 -*-
"""Android-compatible model JSON helpers.

Grayjay Android serializes models with kotlinx.serialization
(encodeDefaults = true, ignoreUnknownKeys = true). These helpers produce and
consume the same JSON shapes so packages exchanged over the sync wire can be
decoded by the real Android app (and vice versa).
"""
import copy
import time

from .util import canon_key, now_seconds, parse_epoch


# Java OffsetDateTime.MIN / MAX epoch seconds. They round-trip through
# Android's OffsetDateTimeSerializer (values above 9_999_999_999 decode as MAX,
# negative values decode as epoch 0 / MIN).
OFFSET_MIN = -31557014135661600
OFFSET_MAX = 31556889832845599
# Values used by the Android defaults; kept in the safe serializer range.
EPOCH_MIN = 0
EPOCH_MAX = 31556889832845599


def platform_id(platform="Unknown", value=None, plugin_id=None,
                claim_type=0, claim_field_type=-1):
    return {
        "platform": platform or "Unknown",
        "value": value,
        "pluginId": plugin_id,
        "claimType": int(claim_type or 0),
        "claimFieldType": int(claim_field_type if claim_field_type is not None else -1),
    }


def author_link(source_id, name="", url="", thumbnail=None, subscribers=None,
                platform=None, value=None):
    return {
        "id": platform_id(platform or source_id or "Unknown", value,
                          plugin_id=source_id),
        "name": name or "",
        "url": url or "",
        "thumbnail": thumbnail,
        "subscribers": subscribers,
    }


def thumbnails_sources(sources):
    return {"sources": [
        {"url": s.get("url"), "quality": int(s.get("quality") or 0)}
        for s in (sources or []) if isinstance(s, dict) and s.get("url") is not None
    ]}


def thumbnail_list_from_url(thumbnail):
    if not thumbnail:
        return []
    return [{"url": thumbnail, "quality": 0}]


def _nullable_datetime(value):
    if value is None or value == "":
        return -1
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return -1


def serialized_video(source_id="", url="", name="", thumbnail="",
                     duration=0, author_name="", author_url="",
                     author_thumbnail=None, datetime=None, view_count=-1,
                     share_url=None, is_live=False, is_short=False,
                     playback_time=-1, playback_date=-1, video_id=None,
                     platform=None):
    sources = thumbnail_list_from_url(thumbnail)
    author = author_link(source_id, author_name, author_url,
                         author_thumbnail, None, platform=platform)
    return {
        "contentType": "MEDIA",
        "id": platform_id(platform or source_id or "Unknown",
                          video_id if video_id is not None else url,
                          plugin_id=source_id or None),
        "name": name or url or "",
        "thumbnails": {"sources": sources},
        "author": author,
        "datetime": _nullable_datetime(datetime),
        "url": url or "",
        "shareUrl": share_url if share_url is not None else (url or ""),
        "duration": int(duration or 0),
        "viewCount": int(view_count if view_count is not None else -1),
        "isShort": bool(is_short),
        "isLive": bool(is_live),
        "playbackTime": int(playback_time if playback_time is not None else -1),
        "playbackDate": _nullable_datetime(playback_date),
    }


def video_from_kodi_content(source_id, content, url=None, name=None):
    """Build a SerializedPlatformVideo from a Kodi/source-plugin content dict."""
    content = content or {}
    thumbs = ((content.get("thumbnails") or {}).get("sources") or [])
    thumb_url = ""
    if thumbs:
        ordered = sorted(thumbs, key=lambda t: int(t.get("quality") or 0))
        thumb_url = ordered[-1].get("url") or ""
    author = content.get("author") or {}
    author_id = author.get("id") or {}
    platform = author_id.get("platform") or source_id or "Unknown"
    author_platform_id = platform_id(
        platform, author_id.get("value"), plugin_id=source_id)
    dt = content.get("datetime")
    if dt is None:
        dt = content.get("dateTime")
    dt_val = _nullable_datetime(dt)
    v = {
        "contentType": content.get("contentType") or "MEDIA",
        "id": platform_id(platform, content.get("id") or url or content.get("url"),
                          plugin_id=source_id),
        "name": name if name is not None else (content.get("name") or content.get("url") or ""),
        "thumbnails": thumbnails_sources(
            [{"url": thumb_url, "quality": 0}] if thumb_url else []),
        "author": {
            "id": author_platform_id,
            "name": author.get("name") or "",
            "url": author.get("url") or "",
            "thumbnail": author.get("thumbnail"),
            "subscribers": author.get("subscribers"),
        },
        "datetime": dt_val,
        "url": url or content.get("url") or "",
        "shareUrl": content.get("shareUrl") or url or content.get("url") or "",
        "duration": int(content.get("duration") or 0),
        "viewCount": int(content.get("viewCount")
                         if content.get("viewCount") is not None else -1),
        "isShort": bool(content.get("isShort") or False),
        "isLive": bool(content.get("isLive") or False),
        "playbackTime": int(content.get("playbackTime")
                            if content.get("playbackTime") is not None else -1),
        "playbackDate": _nullable_datetime(content.get("playbackDate")),
    }
    return v


def video_from_watch_entry(entry):
    entry = entry or {}
    return serialized_video(
        source_id=entry.get("source") or "",
        url=entry.get("url") or "",
        name=entry.get("name") or entry.get("url") or "",
        thumbnail=entry.get("thumbnail") or "",
        duration=entry.get("duration") or 0,
        author_name=entry.get("author_name") or "",
        author_url=entry.get("author_url") or "",
        datetime=entry.get("datetime"),
        view_count=entry.get("view_count", -1),
        video_id=entry.get("video_id"),
    )


def video_from_watch_later(video):
    """Ensure a stored watch-later/playlist video has the full shape."""
    if not isinstance(video, dict):
        return serialized_video()
    out = copy.deepcopy(video)
    out.setdefault("contentType", "MEDIA")
    ident = out.get("id")
    if not isinstance(ident, dict):
        ident = platform_id(extract_video_info(out).get("source") or "Unknown",
                            out.get("url"))
        out["id"] = ident
    ident.setdefault("platform", ident.get("pluginId") or "Unknown")
    ident.setdefault("value", out.get("url"))
    ident.setdefault("pluginId", None)
    ident.setdefault("claimType", 0)
    ident.setdefault("claimFieldType", -1)
    out.setdefault("name", out.get("url") or "")
    th = out.get("thumbnails")
    if not isinstance(th, dict):
        out["thumbnails"] = {"sources": []}
    else:
        th.setdefault("sources", [])
    out.setdefault("author", author_link(ident.get("pluginId") or ident.get("platform") or "Unknown"))
    out.setdefault("datetime", -1)
    out.setdefault("url", "")
    out.setdefault("shareUrl", out.get("url") or "")
    out.setdefault("duration", 0)
    out.setdefault("viewCount", -1)
    out.setdefault("isShort", False)
    out.setdefault("isLive", False)
    out.setdefault("playbackTime", -1)
    out.setdefault("playbackDate", -1)
    return out


def extract_video_info(video, fallback_source=""):
    """Extract the fields Kodi's router/storage care about."""
    video = video or {}
    ident = video.get("id") or {}
    if not isinstance(ident, dict):
        ident = {}
    source = ident.get("pluginId") or ""
    if not source:
        platform = ident.get("platform")
        if platform and platform not in ("Unknown", "URL"):
            source = platform
    if not source:
        source = fallback_source or ""
    thumbs = ((video.get("thumbnails") or {}).get("sources") or [])
    thumb = ""
    if thumbs:
        ordered = sorted(thumbs, key=lambda t: int(t.get("quality") or 0))
        thumb = ordered[-1].get("url") or ""
    author = video.get("author") or {}
    return {
        "source": source,
        "id": ident.get("value"),
        "url": video.get("url") or "",
        "name": video.get("name") or video.get("url") or "",
        "thumbnail": thumb,
        "duration": int(video.get("duration") or 0),
        "author_name": author.get("name") or "",
        "author_url": author.get("url") or "",
        "view_count": video.get("viewCount", -1),
        "datetime": video.get("datetime"),
        "is_live": bool(video.get("isLive") or False),
        "video": video,
    }


def serialized_channel(source_id, url, name="", thumbnail="", banner=None,
                       subscribers=0, description=None, links=None,
                       url_alternatives=None, channel_id=None,
                       claim_type=0, claim_field_type=-1):
    ident = copy.deepcopy(channel_id) if isinstance(channel_id, dict) else {}
    ident.setdefault("platform", source_id or "Unknown")
    ident.setdefault("value", url if not source_id else None)
    ident["pluginId"] = source_id or ident.get("pluginId")
    ident.setdefault("claimType", claim_type)
    ident.setdefault("claimFieldType", claim_field_type)
    return {
        "id": ident,
        "name": name or url or "",
        "thumbnail": thumbnail or "",
        "banner": banner,
        "subscribers": int(subscribers or 0),
        "description": description,
        "url": url or "",
        "links": links if isinstance(links, dict) else {},
        "urlAlternatives": list(url_alternatives or []),
    }


_SUBSCRIPTION_DEFAULTS = {
    "creationTime": 0,
    "doNotifications": False,
    "doFetchLive": False,
    "doFetchStreams": True,
    "doFetchVideos": True,
    "doFetchPosts": False,
    "lastVideo": EPOCH_MAX,
    "lastLiveStream": EPOCH_MAX,
    "lastPost": EPOCH_MAX,
    "lastVideoUpdate": 0,
    "lastStreamUpdate": 0,
    "lastLiveStreamUpdate": 0,
    "lastPostUpdate": 0,
    "lastPeekVideo": 0,
    "uploadInterval": 0,
    "uploadStreamInterval": 0,
    "uploadPostInterval": 0,
    "playbackSeconds": 0,
    "playbackViews": 0,
    "isOther": False,
}


def serialize_subscription(entry):
    """Kodi subscription dict -> Android Subscription JSON."""
    entry = entry or {}
    raw = entry.get("sync_raw") if isinstance(entry.get("sync_raw"), dict) else {}
    out = copy.deepcopy(raw)
    source_id = entry.get("source") or ""
    url = entry.get("url") or ""
    channel = copy.deepcopy(out.get("channel")) if isinstance(out.get("channel"), dict) else {}
    ch_id = channel.get("id") if isinstance(channel.get("id"), dict) else {}
    if source_id:
        ch_id["pluginId"] = source_id
        if not ch_id.get("platform") or ch_id.get("platform") == "Unknown":
            ch_id["platform"] = source_id
    ch_id.setdefault("platform", source_id or "Unknown")
    ch_id.setdefault("value", None)
    ch_id.setdefault("pluginId", source_id or None)
    ch_id.setdefault("claimType", 0)
    ch_id.setdefault("claimFieldType", -1)
    channel["id"] = ch_id
    channel["name"] = entry.get("name") or channel.get("name") or url
    channel["url"] = url
    channel["thumbnail"] = entry.get("thumbnail") or channel.get("thumbnail") or ""
    channel.setdefault("banner", entry.get("banner"))
    channel.setdefault("subscribers", int(entry.get("subscribers") or 0))
    channel.setdefault("description", entry.get("description"))
    channel.setdefault("links", entry.get("links") or {})
    channel.setdefault("urlAlternatives", entry.get("urlAlternatives") or [])
    out["channel"] = channel
    for k, default in _SUBSCRIPTION_DEFAULTS.items():
        out.setdefault(k, default)
    out["creationTime"] = parse_epoch(entry.get("creationTime",
                                                 entry.get("creation_time", 0)))
    out["playbackSeconds"] = int(entry.get("playbackSeconds",
                                           out.get("playbackSeconds") or 0) or 0)
    out["playbackViews"] = int(entry.get("playbackViews",
                                         out.get("playbackViews") or 0) or 0)
    return out


def subscription_from_serialized(obj, source_resolver=None):
    obj = obj or {}
    channel = obj.get("channel") or {}
    url = channel.get("url") or ""
    ch_id = channel.get("id") if isinstance(channel.get("id"), dict) else {}
    source = ch_id.get("pluginId") or ""
    if not source:
        platform = ch_id.get("platform")
        if platform and platform not in ("Unknown", "URL"):
            source = platform
    if not source and source_resolver:
        source = source_resolver(url) or ""
    return {
        "source": source,
        "url": url,
        "name": channel.get("name") or url,
        "thumbnail": channel.get("thumbnail") or "",
        "creationTime": parse_epoch(obj.get("creationTime")),
        "playbackSeconds": int(obj.get("playbackSeconds") or 0),
        "playbackViews": int(obj.get("playbackViews") or 0),
        "banner": channel.get("banner"),
        "subscribers": int(channel.get("subscribers") or 0),
        "description": channel.get("description"),
        "links": channel.get("links") or {},
        "urlAlternatives": channel.get("urlAlternatives") or [],
        "sync_raw": copy.deepcopy(obj),
    }


_GROUP_DEFAULTS = {
    "priority": 99,
    "lastChange": 0,
    "creationTime": 0,
}


def serialize_group(group, member_resolver=None):
    group = group or {}
    raw = group.get("sync_raw") if isinstance(group.get("sync_raw"), dict) else {}
    out = copy.deepcopy(raw)
    out["id"] = group.get("id") or out.get("id") or ""
    out["name"] = group.get("name") or out.get("name") or out["id"]
    urls = group.get("urls")
    if urls is None:
        urls = [m.get("url") for m in (group.get("members") or [])
                if isinstance(m, dict) and m.get("url")]
    out["urls"] = list(urls or [])
    out.setdefault("image", group.get("image"))
    out["priority"] = int(group.get("priority",
                                    out.get("priority", _GROUP_DEFAULTS["priority"]))
                          or 0)
    out["lastChange"] = parse_epoch(group.get("lastChange",
                                              group.get("last_change",
                                                        out.get("lastChange", 0))))
    out["creationTime"] = parse_epoch(group.get("creationTime",
                                                group.get("creation_time",
                                                          out.get("creationTime", 0))))
    return out


def group_from_serialized(obj, source_resolver=None, name_resolver=None):
    obj = obj or {}
    urls = obj.get("urls") or []
    members = []
    for url in urls:
        source = source_resolver(url) if source_resolver else ""
        name = name_resolver(url) if name_resolver else ""
        members.append({"source": source or "", "url": url, "name": name or ""})
    return {
        "id": obj.get("id") or "",
        "name": obj.get("name") or obj.get("id") or "",
        "members": members,
        "image": obj.get("image"),
        "priority": int(obj.get("priority", 99) or 0),
        "lastChange": parse_epoch(obj.get("lastChange")),
        "creationTime": parse_epoch(obj.get("creationTime")),
        "sync_raw": copy.deepcopy(obj),
    }


def serialize_playlist(playlist):
    playlist = playlist or {}
    out = {
        "id": playlist.get("id") or "",
        "name": playlist.get("name") or "",
        "videos": [video_from_watch_later(v) for v in (playlist.get("videos") or [])],
        "dateCreation": parse_epoch(playlist.get("dateCreation")),
        "dateUpdate": parse_epoch(playlist.get("dateUpdate")),
        "datePlayed": parse_epoch(playlist.get("datePlayed")),
    }
    return out


def serialize_history_entry(entry, playlist_id=None):
    entry = entry or {}
    return {
        "video": video_from_watch_entry(entry),
        "position": int(round(float(entry.get("position") or 0))),
        "playlistId": playlist_id if playlist_id is not None else entry.get("playlistId"),
        "date": parse_epoch(entry.get("updated")),
    }
