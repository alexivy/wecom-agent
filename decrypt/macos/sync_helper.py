#!/usr/bin/env python3
"""独立最小权限企微单次同步脚本（供 WeComSyncHelper.app 调用）。

特性：
- 通过排他文件锁（~/.cache/wecom-agent/sync.lock）保证跨进程严格串行；
- 内置 TTL 冷却节流（默认 180 秒，--force 可强制执行）；
- 持久化源库元数据指纹（Info.db / Info.db-wal / Session.db / Session.db-wal），
  源库无变化时跳过重解密，显著降低空闲同步延迟；
- 同步增量消息水位（monitor_state.json / monitor.jsonl）并 APFS 写时复制镜像缓存目录；
- 最后一行输出单行 JSON 状态，便于 C daemon 与诊断工具解析。
"""
import argparse
import fcntl
import hashlib
import json
import os
import sys
import time

_H = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [_H, os.path.dirname(_H)]

from local_io import atomic_output, private_mkdir
from wal_snapshot import _metadata

DEFAULT_STATE_DIR = os.path.expanduser("~/.cache/wecom-agent")
DEFAULT_STATUS_FILE = os.path.join(DEFAULT_STATE_DIR, "sync_status.json")
DEFAULT_LOCK_FILE = os.path.join(DEFAULT_STATE_DIR, "sync.lock")


def _status_path(cli_path=""):
    raw = cli_path or os.environ.get("WECOM_SYNC_STATUS_FILE", "").strip()
    return os.path.expanduser(raw) if raw else DEFAULT_STATUS_FILE


def _lock_path(status_file):
    return os.path.join(os.path.dirname(os.path.abspath(status_file)), "sync.lock")


def _load_status(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_status(path, payload):
    private_mkdir(os.path.dirname(os.path.abspath(path)))
    with atomic_output(path) as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)


def _stamp_for_sources(src_info, src_sess):
    def _meta_list(p):
        m = _metadata(p)
        return list(m) if m is not None else None

    return [
        _meta_list(src_info),
        _meta_list(src_info + "-wal"),
        _meta_list(src_sess),
        _meta_list(src_sess + "-wal"),
    ]


def run_once(*, ttl=180.0, force=False, status_file="", sync_cache=True):
    if os.name != "nt":
        os.umask(0o077)
    started = time.monotonic()
    sfile = _status_path(status_file)
    private_mkdir(os.path.dirname(os.path.abspath(sfile)))
    lfile = _lock_path(sfile)

    lock_fd = os.open(lfile, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        now = time.time()
        prev = _load_status(sfile)
        prev_ts = prev.get("last_sync_ts") if prev.get("ok") else None

        if not force and ttl > 0 and isinstance(prev_ts, (int, float)) and 0 <= (now - prev_ts) < ttl:
            return {
                "ok": True,
                "action": "skipped",
                "reason": "cooldown",
                "age_sec": round(now - prev_ts, 1),
                "ttl_sec": ttl,
                "last_sync_ts": prev_ts,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }

        # 先探测企微容器目录是否被 macOS TCC 拦截，避免 os.path.isdir 返回 False 误报目录不存在
        try:
            import wecom_paths
            os.listdir(wecom_paths._PROFILES)
        except PermissionError as e:
            err = {
                "ok": False,
                "action": "error",
                "error": "permission_denied",
                "detail": str(e),
                "hint": "请在 系统设置 -> 隐私与安全性 -> 完全磁盘访问权限 中添加并勾选 WeComSyncHelper.app，然后重启 LaunchAgent。",
                "last_attempt_ts": now,
                "last_sync_ts": prev_ts,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            _save_status(sfile, err)
            return err
        except OSError:
            pass

        try:
            import monitor
        except SystemExit as e:
            err = {
                "ok": False,
                "action": "error",
                "error": str(e),
                "last_attempt_ts": now,
                "last_sync_ts": prev_ts,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            _save_status(sfile, err)
            return err

        src_info = monitor.SRC_INFO
        src_sess = monitor.SRC_SESS
        dec_info = os.path.join(monitor.DEC, "Info.db")

        try:
            stamp = _stamp_for_sources(src_info, src_sess)
            # 显式验证源库可读，提前暴露 macOS TCC 权限问题
            with open(src_info, "rb") as probe:
                probe.read(16)
        except PermissionError as e:
            err = {
                "ok": False,
                "action": "error",
                "error": "permission_denied",
                "detail": str(e),
                "hint": "请在 系统设置 -> 隐私与安全性 -> 完全磁盘访问权限 中添加并勾选 WeComSyncHelper.app，然后重启 LaunchAgent。",
                "last_attempt_ts": now,
                "last_sync_ts": prev_ts,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            _save_status(sfile, err)
            return err
        except OSError as e:
            err = {
                "ok": False,
                "action": "error",
                "error": "source_unreadable",
                "detail": str(e),
                "last_attempt_ts": now,
                "last_sync_ts": prev_ts,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            _save_status(sfile, err)
            return err

        db_changed = force or (not os.path.exists(dec_info)) or (prev.get("source_stamp") != stamp)
        new_count = 0

        try:
            if db_changed:
                key = monitor.load_messages_key()
                info_path = monitor.decrypt_fresh(key)
                state = json.load(open(monitor.STATE)) if os.path.exists(monitor.STATE) else {}
                profile_id = hashlib.sha256(os.path.realpath(src_info).encode()).hexdigest()
                if state.get("profile") not in (None, profile_id):
                    state = {}
                watermark = int(state.get("watermark", 0))
                last_lid = state.get("last_lid")
                new_msgs, hi, high_lid = monitor.fetch_new(info_path, watermark, last_lid)
                new_count = len(new_msgs)
                if new_msgs:
                    private_mkdir(os.path.dirname(monitor.OUTLOG))
                    fd = os.open(monitor.OUTLOG, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
                    with os.fdopen(fd, "a", encoding="utf-8") as f:
                        for m in new_msgs:
                            f.write(json.dumps(m, ensure_ascii=False) + "\n")
                    with atomic_output(monitor.STATE) as stream:
                        json.dump({"watermark": hi, "last_lid": high_lid, "profile": profile_id}, stream)

            cache_res = None
            if sync_cache:
                cache_target = monitor._resolve_cache_target("", False)
                if cache_target:
                    cache_res = monitor.sync_caches(monitor._source_caches_dir(), cache_target)

        except PermissionError as e:
            err = {
                "ok": False,
                "action": "error",
                "error": "permission_denied",
                "detail": str(e),
                "hint": "请在 系统设置 -> 隐私与安全性 -> 完全磁盘访问权限 中添加并勾选 WeComSyncHelper.app，然后重启 LaunchAgent。",
                "last_attempt_ts": now,
                "last_sync_ts": prev_ts,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            _save_status(sfile, err)
            return err
        except (Exception, SystemExit) as e:
            err = {
                "ok": False,
                "action": "error",
                "error": f"sync_failed: {e}",
                "last_attempt_ts": now,
                "last_sync_ts": prev_ts,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            _save_status(sfile, err)
            return err

        done_ts = time.time()
        result = {
            "ok": True,
            "action": "synced" if db_changed else "checked_unchanged",
            "db_changed": db_changed,
            "new_messages": new_count,
            "cache_synced": cache_res["synced"] if cache_res else 0,
            "cache_unchanged": cache_res["unchanged"] if cache_res else 0,
            "cache_errors": cache_res["errors"] if cache_res else 0,
            "source_stamp": stamp,
            "last_sync_ts": done_ts,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
        _save_status(sfile, result)
        return result
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ttl", type=float, default=float(os.environ.get("WECOM_SYNC_TTL", "180")))
    parser.add_argument("--force", action="store_true", help="忽略 TTL 强制同步一次")
    parser.add_argument("--status-file", default="", help="同步状态 JSON 路径")
    parser.add_argument("--no-sync-cache", action="store_true", help="不执行 Caches 增量镜像")
    args = parser.parse_args()

    res = run_once(
        ttl=max(0.0, args.ttl),
        force=args.force,
        status_file=args.status_file,
        sync_cache=not args.no_sync_cache,
    )
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
