"""导出编排：单格式、固定大目录 `QQ聊天记录导出`、子目录 `名称-账号`。

- txt：只写 chat.txt（无媒体、无报告、无 contacts）
- html：chat.html + media/（只含被引用媒体）
- pdf：只写 chat.pdf（图片由 Edge 嵌入，临时 html/media 用完即删）
- json：chat.json + json-media/（结构化消息及可用媒体）
"""
from __future__ import annotations

import base64
import mimetypes
import os
import re
import shutil
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from qqexport.export import html as html_mod
from qqexport.export import media_copy, pdf as pdf_mod, txt as txt_mod
from qqexport.qq import avatars
from qqexport.export.model import Chat, MediaRef, Message, Segment
from qqexport.export.report import ExportReport
from qqexport.export.cancel import ExportCancelled, check_cancel
from qqexport.export.session import ChatInfo, ExportSource

ROOT_FOLDER = "QQ聊天记录导出"
_FORMATS = {"txt", "html", "pdf", "json"}
_PDF_MESSAGE_LIMIT = 30_000
_PDF_HTML_LIMIT = 128 * 1024 * 1024
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | \
            {f"lpt{i}" for i in range(1, 10)}


@dataclass
class ExportOptions:
    format: str = "html"
    formats: set[str] | None = None
    out_base: Path = field(default_factory=lambda: Path.cwd())
    now: datetime | None = None
    encoding: str = "utf-8"
    allow_large_pdf: bool = False
    edge: Path | None = None
    start_ts: int | None = None
    end_ts: int | None = None
    message_ids: set[int] | None = None
    allow_network: bool = False
    cancel: object | None = None
    require_all_formats: bool = False
    incremental: bool = False
    rebuild: bool = False


def folder_name(info: ChatInfo) -> str:
    title = info.title
    suffix = f"（{info.account}）"
    if info.account and title.endswith(suffix):
        title = title[:-len(suffix)]
    raw = f"{title}-{info.account}"
    cleaned = _INVALID.sub("_", raw).strip().rstrip(". ")
    if not cleaned:
        cleaned = f"{info.kind}-{info.account}"
    if cleaned.lower() in _RESERVED:
        cleaned = "_" + cleaned
    return cleaned


_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\((https?://[^)]+)\)")


def _fetch_image(url: str, cache: dict[str, str | None]) -> str | None:
    if url in cache:
        return cache[url]
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 qqexport/0.1"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read(4 * 1024 * 1024)
        if not (data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG")
                or data.startswith(b"GIF8")):
            cache[url] = None
            return None
        mime = "image/png" if data.startswith(b"\x89PNG") else (
            "image/gif" if data.startswith(b"GIF8") else "image/jpeg")
        uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
    except Exception:
        uri = None
    cache[url] = uri
    return uri


def _expand_markdown_images(messages: list[Message], *,
                            fetch: bool) -> list[Message]:
    """机器人卡片常把图片放在 markdown 里；抽成真正的 image 段。"""
    cache: dict[str, str | None] = {}
    out: list[Message] = []
    for msg in messages:
        if not any(seg.kind == "markdown" and seg.text for seg in msg.segments):
            out.append(msg)
            continue
        segs: list[Segment] = []
        for seg in msg.segments:
            if seg.kind != "markdown" or not seg.text:
                segs.append(seg)
                continue
            text = seg.text
            images: list[Segment] = []
            for alt, url in _MD_IMAGE.findall(text):
                text = text.replace(f"![{alt}]({url})", "[图片]")
                if not fetch:
                    continue
                uri = _fetch_image(url, cache)
                if uri:
                    images.append(Segment(kind="image", media=MediaRef(
                        kind="image", missing=False, data_uri=uri,
                        filename=alt or None)))
            segs.append(replace(seg, text=text))
            segs.extend(images)
        out.append(replace(msg, segments=segs))
    return out


def _relink(messages: list[Message], rel: dict[Path, str]) -> list[Message]:
    if not rel:
        return messages
    out = []
    for msg in messages:
        segs = []
        for seg in msg.segments:
            if seg.media is not None and seg.media.source in rel:
                segs.append(replace(seg, media=replace(
                    seg.media, rel_path=f"media/{rel[seg.media.source]}")))
            else:
                segs.append(seg)
        out.append(replace(msg, segments=segs))
    return out


def _fetch_remote_image(url: str,
                        cache: dict[str, str | None]) -> str | None:
    if url in cache:
        return cache[url]
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "QQ/9.9.36", "Referer": "https://im.qq.com/",
            "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read(8 * 1024 * 1024)
        if not (data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG")
                or data.startswith(b"GIF8")):
            cache[url] = None
            return None
        mime = ("image/png" if data.startswith(b"\x89PNG") else
                "image/gif" if data.startswith(b"GIF8") else "image/jpeg")
        uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
    except Exception:
        uri = None
    cache[url] = uri
    return uri


def _inline_images(messages: list[Message], *, allow_network=False, cancel=None) -> list[Message]:
    if not allow_network:
        return messages
    remote_cache: dict[str, str | None] = {}
    out: list[Message] = []
    for msg in messages:
        check_cancel(cancel)
        segs = []
        for seg in msg.segments:
            m = seg.media
            if (seg.kind == "image" and m is not None
                    and not m.data_uri):
                uri = None
                # 本机图片在 HTML 写入当前消息时编码，避免整库 base64 常驻。
                if not m.source and m.remote_url and allow_network:
                    uri = _fetch_remote_image(m.remote_url, remote_cache)
                if uri:
                    segs.append(replace(seg, media=replace(
                        m, data_uri=uri, rel_path=None, missing=False)))
                    continue
            segs.append(seg)
        out.append(replace(msg, segments=segs))
    return out


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32",use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error()!=87  # INVALID_PARAMETER 为已不存在；访问拒绝保守保留。
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def _cleanup_stale(root: Path) -> None:
    """发布中断时恢复最后一份旧产物，再清理已完成的替换。"""
    backups = []
    for path in root.iterdir():
        if path.is_symlink() or path.is_junction() or not path.is_dir():
            continue
        match = re.fullmatch(r"\.tmp-(\d+)-\d+", path.name)
        if match and not _pid_alive(int(match[1])):
            shutil.rmtree(path, ignore_errors=True)
        match = re.fullmatch(r"(.+)\.old-(\d+)-(\d+)", path.name)
        if match and match[1] not in {".", ".."}:
            backups.append((int(match[3]), int(match[2]), path, path.with_name(match[1])))

    active_targets = {target for _, pid, _, target in backups if _pid_alive(pid)}
    for _, _, backup, target in sorted(backups, reverse=True):
        if target in active_targets:
            continue
        if target.exists():
            shutil.rmtree(backup, ignore_errors=True)
        else:
            try:
                _rename_dir(backup, target)
            except OSError:
                # 另一进程可能正在恢复或占用文件。留待下次重试。
                active_targets.add(target)


def _rename_dir(source: Path, target: Path) -> None:
    # Defender/索引器可能短暂持有刚生成的文件；只重试 Windows 的共享/访问锁。
    for attempt in range(6):
        try:
            source.rename(target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))


def _commit_dir(work: Path, final: Path) -> None:
    """把已完成的临时目录原子换到目标位置；失败时恢复旧目录。"""
    backup: Path | None = None
    if final.exists():
        backup = final.with_name(f"{final.name}.old-{os.getpid()}-{time.time_ns()}")
        _rename_dir(final, backup)
    try:
        _rename_dir(work, final)
    except BaseException:
        if backup is not None and not final.exists():
            _rename_dir(backup, final)
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)


def validate_destination(source, destination):
    for protected in source.meta.get("protected_dirs",()):
        if Path(destination).resolve().is_relative_to(Path(protected).resolve()):
            raise ValueError("导出不能写入只读资料或临时数据目录")
    account = source.meta.get("account")
    if account is not None and not source.meta.get("synthetic"):
        if Path(destination).resolve().is_relative_to(account.data_dir.resolve()):
            raise ValueError("导出目录不能位于 QQ 源数据目录内")


def _export_pdf(chat: Chat, work: Path, html_options: html_mod.HtmlOptions,
                html_result: html_mod.HtmlResult | None, opts: ExportOptions) -> str | None:
    message_count = len(chat.messages)
    if message_count > _PDF_MESSAGE_LIMIT and not opts.allow_large_pdf:
        return f"消息超过 {_PDF_MESSAGE_LIMIT} 条，未生成 PDF"
    limit = None if opts.allow_large_pdf else _PDF_HTML_LIMIT
    size_error = "PDF 打印内容超过 128 MiB，请缩小导出范围"
    output = work / "chat.pdf"

    def print_document(document: Path) -> str | None:
        if limit is not None and document.stat().st_size > limit:
            return size_error
        result = pdf_mod.write_pdf(document, output, edge=opts.edge, cancel=opts.cancel)
        if not result.ok:
            output.unlink(missing_ok=True)
        return result.error

    if html_result is not None and html_result.shards == 1:
        return print_document(html_result.files[0])

    with tempfile.TemporaryDirectory(prefix=".print-", dir=work) as temporary:
        print_options = replace(html_options, shard_size=max(1, message_count),
                                link_files=False, max_bytes=limit)
        try:
            document = html_mod.write_html(chat, Path(temporary), print_options).files[0]
        except html_mod.HtmlSizeLimitExceeded:
            return size_error
        return print_document(document)


def export_chats(source: ExportSource, chat_ids: list[str],
                 opts: ExportOptions) -> ExportReport:
    if opts.incremental:
        from qqexport.export.incremental import export_incremental
        return export_incremental(source,chat_ids,opts)
    formats = {f.lower() for f in (opts.formats or {opts.format})}
    if not formats or formats - _FORMATS:
        raise ValueError(f"不支持的格式：{formats}")
    started = time.monotonic()
    check_cancel(opts.cancel)
    now = opts.now or datetime.now()
    root = opts.out_base / ROOT_FOLDER
    validate_destination(source,root)
    root.mkdir(parents=True, exist_ok=True)
    _cleanup_stale(root)

    infos = {i.chat_id: i for i in source.chats()}
    report = ExportReport(
        started_at=now.isoformat(timespec="seconds"), uin=source.account_uin,
        chats_requested=len(chat_ids), warnings=list(source.warnings))
    dec = source.meta.get("decrypt")
    if dec is not None:
        report.page_count = getattr(dec, "page_count", 0)
        report.corrupt_pages = getattr(dec, "corrupt_pages", 0)
        report.wal_frames = getattr(dec, "wal_frames", 0)
        report.wal_last_commit_frame = getattr(dec, "wal_last_commit_frame", 0)
        report.db_size_bytes = source.msg_db.stat().st_size

    for chat_id in chat_ids:
        check_cancel(opts.cancel)
        info = infos.get(chat_id)
        if info is None:
            report.warnings.append(f"未找到会话 {chat_id}")
            continue
        messages = []
        select = getattr(source, "iter_selected_messages", None)
        if select and any(value is not None for value in (opts.start_ts, opts.end_ts, opts.message_ids)):
            records = select(chat_id, start_ts=opts.start_ts, end_ts=opts.end_ts,
                             message_ids=opts.message_ids, cancel=opts.cancel)
        else:
            records = source.iter_messages(chat_id)
        for message in records:
            check_cancel(opts.cancel)
            if message.is_system:
                continue
            if opts.message_ids is not None and message.msg_id not in opts.message_ids:
                continue
            if opts.start_ts is not None and message.ts < opts.start_ts:
                continue
            if opts.end_ts is not None and message.ts > opts.end_ts:
                continue
            messages.append(message)
        refs = [s.media for m in messages for s in m.segments if s.media is not None]
        final = root / folder_name(info)
        work = root / f".tmp-{os.getpid()}-{time.time_ns()}"
        committed = False
        produced_formats = set()
        failure = "未生成文件，请检查保存位置和磁盘空间"
        pdf_error = None
        try:
            work.mkdir(parents=True)
            json_missing = 0
            if "json" in formats:
                from qqexport.export import structured
                from qqexport.export.serde import SnapshotError

                try:
                    found, json_missing, size = structured.write_json(info, messages, work, cancel=opts.cancel)
                    if not formats & {"html", "pdf"}:
                        report.media_referenced += found + json_missing
                        report.media_found += found
                        report.media_missing += json_missing
                        report.media_bytes += size
                except (OSError, ValueError, SnapshotError) as exc:
                    (work / "chat.json").unlink(missing_ok=True)
                    shutil.rmtree(work / "json-media", ignore_errors=True)
                    report.warnings.append(f"{chat_id}: JSON ({type(exc).__name__})")
            if formats - {"json"}:
                messages = _expand_markdown_images(
                    messages, fetch=opts.allow_network and bool(formats & {"html", "pdf"}))
                refs = [s.media for m in messages for s in m.segments if s.media is not None]
            if formats - {"json"} == {"txt"}:
                chat = Chat(kind=info.kind, peer_id=info.peer, title=info.title,
                            subtitle=info.subtitle, messages=messages)
                txt_mod.write_txt(chat, work / "chat.txt",
                                  txt_mod.TxtOptions(encoding=opts.encoding,cancel=opts.cancel))
            elif formats & {"html", "pdf"}:
                keep_html = "html" in formats
                rel: dict[Path, str] = {}
                report.media_referenced += len(refs)
                report.media_found += sum(
                    1 for r in refs if r.source is not None and not r.missing)
                report.media_missing += sum(
                    1 for r in refs if r.source is None or r.missing)
                report.media_bytes += sum(
                    (r.size if r.size is not None else r.source.stat().st_size)
                    for r in refs if r.source is not None and not r.missing
                    and r.source.is_file())
                file_refs = ([r for r in refs if r.kind in {"file","voice","video"}]
                             if keep_html else [])
                if file_refs:
                    copied = media_copy.copy_media(file_refs, work / "media",cancel=opts.cancel)
                    rel = copied.rel_by_source
                relinked = _inline_images(_relink(messages, rel), allow_network=opts.allow_network,cancel=opts.cancel)
                if opts.allow_network and not source.meta.get("synthetic"):
                    relinked = avatars.add_avatars(relinked)
                nt_data = Path(source.meta.get("nt_data") or
                               avatars.nt_data_dir(source.msg_db))
                emoji = avatars.add_emoji(relinked, nt_data)
                chat = Chat(kind=info.kind, peer_id=info.peer, title=info.title,
                            subtitle=info.subtitle, messages=relinked)
                html_options = html_mod.HtmlOptions(
                    now=now, account_uin=source.meta.get("display_account",source.account_uin),
                    emoji_map=emoji, index_name="chat.html", link_files=keep_html,
                    cancel=opts.cancel)
                html_result = html_mod.write_html(chat, work, html_options) if keep_html else None
                if "pdf" in formats:
                    pdf_error = _export_pdf(chat, work, html_options, html_result, opts)
                    if pdf_error:
                        report.pdf_error = pdf_error
                        report.warnings.append(f"{chat_id}: {pdf_error}")
                if "txt" in formats:
                    txt_mod.write_txt(chat, work / "chat.txt",
                                      txt_mod.TxtOptions(encoding=opts.encoding,cancel=opts.cancel))

            produced_formats = {ext for ext in formats if (work / f"chat.{ext}").is_file()}
            if produced_formats and (formats == produced_formats or not opts.require_all_formats):
                check_cancel(opts.cancel)
                _commit_dir(work, final)
                committed = True
            else:
                shutil.rmtree(work, ignore_errors=True)
        except BaseException as exc:
            shutil.rmtree(work, ignore_errors=True)
            if isinstance(exc,ExportCancelled) or not isinstance(exc,Exception):
                raise
            report.warnings.append(f"{chat_id}: {type(exc).__name__}")

        missing_media = any(not ref.data_uri and (ref.missing or not ref.source) for ref in refs)
        unknown_content = any(segment.kind == "unknown" for message in messages for segment in message.segments)
        outcomes = {}
        for ext in sorted(formats):
            if committed and ext in produced_formats:
                reasons = []
                if unknown_content:
                    reasons.append("含未解析消息，已保留类型占位")
                if (missing_media and ext in {"html", "pdf"}) or (ext == "json" and json_missing):
                    reasons.append("部分媒体未缓存，已保留缺失提示")
                outcomes[ext] = {"status": "degraded" if reasons else "written", "reason": " · ".join(reasons)}
            else:
                reason = pdf_error if ext == "pdf" and pdf_error else failure
                if ext in produced_formats:
                    reason = "本次文件未提交，已有导出保留"
                outcomes[ext] = {"status": "failed", "reason": reason}
        report.format_results[chat_id] = outcomes

        report.messages_total += len(messages)
        if committed:
            report.exported_dirs.append(str(final))
            report.chats_exported += 1
            for m in messages:
                bad = not m.segments or any(s.kind == "unknown" for s in m.segments)
                report.messages_degraded += 1 if bad else 0
                report.messages_ok += 0 if bad else 1
                for s in m.segments:
                    report.segments_by_kind[s.kind] = \
                        report.segments_by_kind.get(s.kind, 0) + 1
                    if s.unknown_field:
                        report.unknown_fields[s.unknown_field] = \
                            report.unknown_fields.get(s.unknown_field, 0) + 1
                    if s.kind == "forward_nt":
                        report.forwards_nt_unexpanded += 1
                    if s.kind == "forward_legacy":
                        report.forwards_legacy_rendered += 1
                    if s.kind == "voice":
                        report.voice_raw += 1
        else:
            report.messages_failed += len(messages)
    report.finished_at = datetime.now().isoformat(timespec="seconds")
    report.duration_s = round(time.monotonic() - started, 2)
    return report
