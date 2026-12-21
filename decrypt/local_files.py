"""Associate cached documents and media with local WeCom messages."""

import hashlib
import zipfile
from pathlib import Path

try:
    from . import read_doc
    from .local_io import atomic_output, private_mkdir
    from .media_manifest import (
        MEDIA_TYPES,
        CacheIndex,
        _resource_fields,
        contained,
        image_suffix,
        resource,
    )
    from .protobuf_fields import fields, single_image_card
    from .windows_forwards import parse_forward
except ImportError:
    import read_doc
    from local_io import atomic_output, private_mkdir
    from media_manifest import (
        MEDIA_TYPES,
        CacheIndex,
        _resource_fields,
        contained,
        image_suffix,
        resource,
    )
    from protobuf_fields import fields, single_image_card
    from windows_forwards import parse_forward

_PERMISSION_HINT = (
    "读取企业微信缓存目录被系统权限拒绝（Operation not permitted）。"
    "请在 macOS「系统设置 → 隐私与安全性」为当前客户端/终端授予访问其他 App 数据或完全磁盘访问权限后重启，或设置 WECOM_CACHE_DIR。"
)
_DOCX_MAX_IMAGES = 20
_DOCX_MAX_IMAGE_BYTES = 20 * 1024 * 1024


def _visual_hint(path, reason):
    return f"{read_doc.VISUAL_MARK} {path} — {reason}（请用多模态 Read 直接看）"


def _detect_image_suffix(path):
    try:
        with Path(path).open("rb") as stream:
            return image_suffix(stream.read(16))
    except OSError:
        return ""


def _safe_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def _extract_docx_images(path, cache_root):
    """Extract embedded images from a .docx archive into a private cache subdir for multimodal Read."""
    extracted = []
    try:
        src = Path(path)
        st = src.stat()
        key = hashlib.sha256(f"{src.resolve()}:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()[:16]
        out_dir = Path(cache_root).expanduser().resolve() / ".extracted" / f"docx-{key}"
        with zipfile.ZipFile(src, "r") as zf:
            members = sorted(
                info for info in zf.infolist()
                if info.filename.startswith("word/media/") and not info.is_dir()
                and 0 < info.file_size <= _DOCX_MAX_IMAGE_BYTES
            )
            for idx, info in enumerate(members[:_DOCX_MAX_IMAGES], 1):
                with zf.open(info, "r") as stream:
                    data = stream.read(_DOCX_MAX_IMAGE_BYTES + 1)
                if len(data) > _DOCX_MAX_IMAGE_BYTES:
                    continue
                suffix = image_suffix(data[:16])
                if not suffix:
                    continue
                private_mkdir(out_dir)
                target = out_dir / f"image-{idx:02d}{suffix}"
                if not target.exists() or target.stat().st_size != len(data):
                    with atomic_output(target, binary=True) as output:
                        output.write(data)
                extracted.append(str(target))
    except (OSError, zipfile.BadZipFile, KeyError):
        return []
    return extracted


def _populate_file_entry(entry, path, cache_root, *, full=False, pdf_visual_only=False):
    ext = Path(path).suffix.lower()
    if ext == ".pdf":
        entry["visual"] = _visual_hint(path, "PDF 原件")
        if not pdf_visual_only:
            body = read_doc.read_file(str(path), limit=20000 if full else 8000)
            if not body.startswith(read_doc.VISUAL_MARK):
                entry["content"] = body
        return

    body = read_doc.read_file(
        str(path),
        limit=20000 if full else 8000,
        row_cap=2000 if full else read_doc.ROW_CAP,
    )
    if body.startswith(read_doc.VISUAL_MARK):
        entry["visual"] = body
    else:
        suffix = _detect_image_suffix(path) if body.startswith("[") else ""
        if suffix:
            entry["media_suffix"] = suffix
            entry["visual"] = _visual_hint(path, f"图片({suffix.lstrip('.')})")
        else:
            entry["content"] = body

    if ext == ".docx" and cache_root:
        images = _extract_docx_images(path, cache_root)
        if images:
            entry["embedded_images"] = images
            if not entry.get("visual"):
                entry["visual"] = _visual_hint(images[0], f"docx 含 {len(images)} 张内嵌图，已提取到 embedded_images")


def open_files(store, cache_root, keyword, *, full=False):
    if not keyword.strip():
        raise ValueError("keyword 不能为空")
    index = CacheIndex(cache_root)
    result = []
    for row in store.iter_messages():
        if row["type_code"] != 15:
            continue
        reference = resource(row)
        if reference is None or keyword.casefold() not in reference[1].casefold():
            continue
        status, reason, path = index.resolve(row)
        entry = {"name": reference[1], "local_id": row["local_id"], "conv_id": row["conv_id"],
                 "sender": row["sender"], "time": row["time"], "conv": row["conversation"],
                 "status": status, "reason": reason, "local": str(path) if path else None,
                 "content": None, "visual": None}
        if path is not None:
            _populate_file_entry(entry, path, index.root, full=full, pdf_visual_only=False)
        result.append(entry)
    payload = {"keyword": keyword, "count": len(result), "files": result}
    if index.permission_denied:
        payload["hint"] = _PERMISSION_HINT
    return payload


def _read_forwarded_images(record, index):
    items = []
    for child_path, raw in record.images:
        item = {
            "child_path": list(child_path),
            "status": None,
            "reason": None,
            "local": None,
            "size": None,
            "media_suffix": None,
            "visual": None,
        }
        try:
            payload = fields(raw)
        except ValueError:
            item.update(status="unsupported", reason="invalid_image_payload")
            items.append(item)
            continue
        reference = _resource_fields(payload, 14)
        if reference is None:
            item.update(status="unsupported", reason="unsupported_message_profile")
            items.append(item)
            continue
        if index is None:
            item.update(status="not_found", reason="cache_root_unavailable")
            items.append(item)
            continue
        identifier, _ = reference
        sizes = {
            size for number in (4, 19) for size in payload.get(number, ())
            if isinstance(size, int) and size > 0
        }
        status, reason, source = index.resolve_forwarded_image(identifier, sizes, None)
        if source is None:
            item.update(status=status, reason=reason)
            items.append(item)
            continue
        if source.is_symlink() or not contained(source, index.root):
            item.update(status="unreadable", reason="unsafe_source_path")
            items.append(item)
            continue
        suffix = _detect_image_suffix(source)
        if not suffix:
            item.update(status="encrypted_unsupported", reason="unrecognized_or_encrypted_image",
                        local=str(source), size=_safe_size(source))
        else:
            item.update(status=status, reason=reason, local=str(source), size=_safe_size(source),
                        media_suffix=suffix, visual=_visual_hint(source, f"图片({suffix.lstrip('.')})"))
        items.append(item)
    return items


def read_media(store, cache_root, local_id, *, conversation=None, full=False):
    row = store.get_message(local_id, conversation=conversation)
    entry = {
        "local_id": row["local_id"],
        "server_id": row["server_id"],
        "conv_id": row["conv_id"],
        "conversation": row["conversation"],
        "sender": row["sender"],
        "time": row["time"],
        "type_code": row["type_code"],
        "type": row["type"],
        "message_content": row["content"],
        "kind": None,
        "name": None,
        "status": None,
        "reason": None,
        "local": None,
        "size": None,
        "media_suffix": None,
        "content": None,
        "visual": None,
    }

    target_row = row
    if row["table"] == "MESSAGE" and row["type_code"] == 123:
        card = single_image_card(row["_raw"])
        if card is None:
            entry.update(status="unsupported", reason="unsupported_message_profile")
            return entry
        target_row = dict(row, type_code=14, _raw=card[1])
        entry["kind"] = "image"
    elif store.platform == "windows" and row["type_code"] == 4:
        record = parse_forward(row["_raw"])
        if record is None or (not record.images and not record.issues):
            entry.update(status="unsupported", reason="not_a_media_message")
            return entry
        entry["kind"] = "image"
        index = CacheIndex(cache_root, index_windows_images=True) if cache_root else None
        items = _read_forwarded_images(record, index)
        entry["items"] = items
        if record.issues:
            entry["issues"] = [{"child_path": list(p), "reason": r} for p, r in record.issues]
        resolved = [it for it in items if it["status"] == "resolved"]
        if resolved and len(resolved) < len(items):
            entry.update(status="partial", reason="embedded_images_partially_resolved")
        elif record.issues:
            entry.update(status="partial" if resolved else "unsupported", reason="incomplete_forward")
        elif resolved and len(resolved) == len(items):
            entry.update(status="resolved", reason="embedded_images_resolved")
        elif items and len({it["status"] for it in items}) == 1:
            entry.update(status=items[0]["status"], reason=items[0]["reason"])
        else:
            entry.update(status="unresolved", reason="embedded_images_unresolved")
        if index is not None and index.permission_denied:
            entry["hint"] = _PERMISSION_HINT
        return entry
    elif row["type_code"] in (14, 15, 16, 29):
        entry["kind"] = MEDIA_TYPES[row["type_code"]]
    else:
        entry.update(status="unsupported", reason="not_a_media_message")
        return entry

    reference = resource(target_row)
    if reference is not None and reference[1]:
        entry["name"] = reference[1]
    if not cache_root:
        entry.update(status="not_found", reason="cache_root_unavailable")
        return entry

    index = CacheIndex(cache_root)
    status, reason, path = index.resolve(target_row)
    entry.update(status=status, reason=reason)
    if path is None:
        if index.permission_denied:
            entry["hint"] = _PERMISSION_HINT
        return entry

    if path.is_symlink() or not contained(path, index.root):
        entry.update(status="unreadable", reason="unsafe_source_path")
        return entry

    entry["local"] = str(path)
    entry["size"] = _safe_size(path)

    if entry["kind"] == "image":
        suffix = _detect_image_suffix(path)
        if not suffix:
            entry.update(status="encrypted_unsupported", reason="unrecognized_or_encrypted_image")
            return entry
        entry["media_suffix"] = suffix
        entry["visual"] = _visual_hint(path, f"图片({suffix.lstrip('.')})")
    elif entry["kind"] == "file":
        _populate_file_entry(entry, path, index.root, full=full, pdf_visual_only=not full)
    return entry


def print_files(result):
    for entry in result["files"]:
        print(f"《{entry['name']}》 {entry['sender']} {entry['time']} @ {entry['conv']} (ID={entry['local_id']})")
        print(entry["visual"] or entry["content"] or f"[{entry['status']}: {entry['reason']}]")
        print()
    print(f"匹配 {result['count']} 条文件消息")
    if result.get("hint"):
        print(f"提示: {result['hint']}")


def print_media(result):
    label = result.get("name") or result.get("type") or result.get("kind") or "媒体"
    print(f"[{result['time']}] {result['conversation']} | {result['sender']} ({label}, ID={result['local_id']})")
    if result.get("visual"):
        print(result["visual"])
    elif result.get("content"):
        print(result["content"])
    elif result.get("items"):
        for item in result["items"]:
            child = ".".join(map(str, item["child_path"]))
            print(f"  子项 {child}: {item['visual'] or item['local'] or item['status'] + ': ' + str(item['reason'])}")
    elif result.get("local"):
        print(f"本地路径: {result['local']} ({result['status']})")
    else:
        print(f"[{result['status']}: {result['reason']}]")
    if result.get("hint"):
        print(f"提示: {result['hint']}")
