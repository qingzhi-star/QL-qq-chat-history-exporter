"""写出便携的结构化聊天记录，避免暴露 QQ 缓存路径和媒体下载地址。"""
from __future__ import annotations

import json
from pathlib import PureWindowsPath

from qqexport.export.cancel import check_cancel
from qqexport.export.serde import MediaSnapshot, SnapshotError


def write_json(info, messages, destination, *, cancel=None) -> tuple[int, int, int]:
    """逐条编码消息。返回可用媒体数、缺失媒体数和可用媒体字节数。"""
    snapshot = MediaSnapshot(destination / "json-media", cancel)
    found = missing = media_bytes = 0

    def encode_message(message, depth=0):
        nonlocal found, missing, media_bytes
        check_cancel(cancel)
        if depth > 8:
            raise SnapshotError("回复层级过深")
        segments = []
        for segment in message.segments:
            item = {"type": segment.kind}
            for key in ("text", "face_id", "target_uin", "forward_previews", "unknown_field"):
                value = getattr(segment, key)
                if value is not None:
                    item[key] = value
            if segment.media is not None:
                media = snapshot.media(segment.media)
                if media.missing:
                    missing += 1
                else:
                    found += 1
                    media_bytes += media.source.stat().st_size
                item["media"] = {
                    "type": media.kind,
                    "filename": PureWindowsPath(media.filename).name if media.filename else None,
                    "path": f"json-media/{media.rel_path}" if media.rel_path else None,
                    "missing": media.missing,
                    "width": media.width,
                    "height": media.height,
                    "size": media.size,
                    "duration_ms": media.duration_ms,
                }
            if segment.quoted is not None:
                item["quoted"] = encode_message(segment.quoted, depth + 1)
            segments.append(item)
        return {
            "id": str(message.msg_id),
            "timestamp": message.ts,
            "sender": {"name": message.sender_name, "qq": message.sender_uin},
            "is_self": message.is_self,
            "is_recall": message.is_recall,
            "segments": segments,
        }

    header = {
        "schema_version": 1,
        "chat": {"id": info.chat_id, "type": info.kind,
                 "account": info.account, "title": info.title},
    }
    with (destination / "chat.json").open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(header, ensure_ascii=False)[:-1] + ',\n"messages": [')
        for index, message in enumerate(messages):
            stream.write(",\n" if index else "\n")
            stream.write(json.dumps(encode_message(message), ensure_ascii=False))
        stream.write("\n]}\n")
    return found, missing, media_bytes
