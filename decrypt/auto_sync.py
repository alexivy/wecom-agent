"""MCP 读取前按需触发本地企微同步（带跨进程冷却节流与超时降级）。

设计目标：
1. 不要求 MCP 宿主（IDE / Agent）拥有 macOS 完全磁盘访问权限，而是通过
   私有 Unix Domain Socket 向独立最小权限的本地 WeComSyncHelper 请求同步。
2. 3 分钟（默认 WECOM_AUTO_SYNC_TTL=180）内最多同步一次：先检查共享状态文件
   的 last_sync_ts，未到期时 0.1ms 内直接放行，不触发 socket 连接。
3. 同步不可用、权限未授权或超时时，绝不阻塞或中断本地快照读取，并在短冷却
   窗口内避免反复重试拖慢后续查询。
"""
import json
import os
import socket
import sys
import time

DEFAULT_SOCKET_PATH = os.path.expanduser("~/.cache/wecom-agent/sync.sock")
DEFAULT_STATUS_PATH = os.path.expanduser("~/.cache/wecom-agent/sync_status.json")
DEFAULT_TIMEOUT_SEC = 25.0
FAILURE_RETRY_COOLDOWN_SEC = 30.0

_last_failure_monotonic = 0.0
_last_result = None


def _parse_positive_float(raw, default=0.0):
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    try:
        val = float(text)
    except ValueError:
        return default
    return val if val > 0 else 0.0


def get_ttl_seconds():
    return _parse_positive_float(os.environ.get("WECOM_AUTO_SYNC_TTL"), 0.0)


def get_socket_path():
    raw = os.environ.get("WECOM_SYNC_SOCKET", "").strip()
    return os.path.expanduser(raw) if raw else DEFAULT_SOCKET_PATH


def get_status_path():
    raw = os.environ.get("WECOM_SYNC_STATUS_FILE", "").strip()
    return os.path.expanduser(raw) if raw else DEFAULT_STATUS_PATH


def get_timeout_seconds():
    val = _parse_positive_float(os.environ.get("WECOM_AUTO_SYNC_TIMEOUT"), DEFAULT_TIMEOUT_SEC)
    return val if val > 0 else DEFAULT_TIMEOUT_SEC


def _read_last_sync_ts(status_path):
    try:
        with open(status_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not data.get("ok"):
            return None
        ts = data.get("last_sync_ts")
        return float(ts) if isinstance(ts, (int, float)) else None
    except (OSError, ValueError, TypeError):
        return None


def _request_sync_over_socket(sock_path, timeout_sec):
    if not hasattr(socket, "AF_UNIX"):
        return {"ok": False, "action": "unavailable", "error": "af_unix_unsupported"}
    if not os.path.exists(sock_path):
        return {"ok": False, "action": "unavailable", "error": "socket_missing"}

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_sec)
        sock.connect(sock_path)
        sock.sendall(b"SYNC\n")
        chunks = []
        total = 0
        while total < 65536:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
            total += len(data)
            if b"\n" in data:
                break
    except socket.timeout:
        return {"ok": False, "action": "timeout", "error": "sync_timeout"}
    except OSError as e:
        return {"ok": False, "action": "error", "error": f"socket_error: {e}"}
    finally:
        try:
            sock.close()
        except OSError:
            pass

    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return {"ok": False, "action": "error", "error": "empty_response"}
    line = raw.splitlines()[-1]
    try:
        parsed = json.loads(line)
        return parsed if isinstance(parsed, dict) else {"ok": False, "action": "error", "error": "invalid_json"}
    except json.JSONDecodeError:
        return {"ok": False, "action": "error", "error": "invalid_json", "raw": line[:200]}


def maybe_sync_before_read(*, now=None, monotonic_now=None):
    """在本地读取前按 TTL 节流触发一次同步。始终安全返回状态字典，不抛异常。"""
    global _last_failure_monotonic, _last_result

    ttl = get_ttl_seconds()
    if ttl <= 0:
        return {"ok": True, "action": "disabled"}

    if sys.platform == "win32":
        return {"ok": True, "action": "unsupported_platform"}

    wall_now = time.time() if now is None else float(now)
    mono_now = time.monotonic() if monotonic_now is None else float(monotonic_now)

    # 1. 快路径：共享状态文件显示仍在冷却期内，直接放行
    status_path = get_status_path()
    last_ts = _read_last_sync_ts(status_path)
    if last_ts is not None and 0 <= (wall_now - last_ts) < ttl:
        res = {
            "ok": True,
            "action": "skipped",
            "reason": "cooldown",
            "age_sec": round(wall_now - last_ts, 1),
            "ttl_sec": ttl,
        }
        _last_result = res
        return res

    # 2. 失败短冷却：helper 未启动或未授权时，避免连续多次调用反复卡顿
    if _last_failure_monotonic > 0 and (mono_now - _last_failure_monotonic) < FAILURE_RETRY_COOLDOWN_SEC:
        res = {
            "ok": False,
            "action": "skipped",
            "reason": "failure_cooldown",
        }
        _last_result = res
        return res

    # 3. 通过私有 Unix Socket 请求独立 helper 同步
    res = _request_sync_over_socket(get_socket_path(), get_timeout_seconds())
    if not res.get("ok"):
        _last_failure_monotonic = mono_now
    else:
        _last_failure_monotonic = 0.0
    _last_result = res
    return res


def last_sync_result():
    return _last_result


def _reset_state_for_tests():
    global _last_failure_monotonic, _last_result
    _last_failure_monotonic = 0.0
    _last_result = None
