"""The restart notice and the holds against a deploy (Trac
/trac_mcp_server #367).

A *notice* is a file only the operator writes; its text goes into every
tool result while it is valid. A *hold* is a file this server writes, to
ask a deploy to wait. Both are ``key=value`` lines with times in epoch
seconds, the interface to the deploy script, so it can use plain ``sh``.
"""

import errno
import logging
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import mcp.types as types

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 4096
MAX_HOLDS = 20
MAX_MINUTES = 60
NOTICE_CAP_MINUTES = 10
MAX_REASON = 200
MAX_HOLDER = 100
MAX_NOTICE_TEXT = 300

_TIME = re.compile(r"[0-9]{1,12}")
_HOLD_ID = re.compile(r"[0-9a-f]{8}")
_HOLD_NAME = re.compile(r"([0-9a-f]{8})\.hold")

_holds_dir: str | None = None
_notice_file: str | None = None
# Path -> what was last logged about it, so a bad file is reported once
# and not on every call.
_logged: dict[str, tuple] = {}


@dataclass(frozen=True)
class Notice:
    text: str
    ends: int
    hold_before: int | None


@dataclass(frozen=True)
class Hold:
    id: str
    holder: str
    reason: str
    taken: int
    expires: int


class RestartImminent(Exception):
    """No new hold: the announced restart is too close."""

    def __init__(self, ends: int):
        super().__init__(ends)
        self.ends = ends


class TooManyHolds(Exception):
    """``MAX_HOLDS`` holds are active already."""


class _BadFile(Exception):
    def __init__(self, reason: str, st: os.stat_result | None = None):
        super().__init__(reason)
        self.reason = reason
        self.st = st


def configure(holds_dir: str | None, notice_file: str | None) -> None:
    global _holds_dir, _notice_file
    _holds_dir = holds_dir
    _notice_file = notice_file
    _logged.clear()


def _now() -> float:
    return time.time()


def iso(timestamp: int) -> str | None:
    """UTC with "Z"; None past the year 9999."""
    try:
        moment = datetime.fromtimestamp(timestamp, timezone.utc)
    except (OverflowError, ValueError, OSError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _read_fields(path: str) -> dict[str, str] | None:
    """The ``key=value`` lines of ``path``, or None if there is no file.

    Raises ``_BadFile``. Never blocks on a FIFO and follows no symlink.
    """
    flags = os.O_RDONLY
    for name in ("O_NONBLOCK", "O_NOFOLLOW", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise _BadFile(e.strerror or str(e)) from None
    st = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _BadFile("not a regular file", st)
        data = b""
        while len(data) <= MAX_FILE_BYTES:
            chunk = os.read(fd, MAX_FILE_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError as e:
        raise _BadFile(e.strerror or str(e), st) from None
    finally:
        os.close(fd)
    if len(data) > MAX_FILE_BYTES:
        raise _BadFile(f"larger than {MAX_FILE_BYTES} bytes", st)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _BadFile("not UTF-8", st) from None
    fields: dict[str, str] = {}
    for line in text.split("\n"):
        if not line:
            continue
        key, separator, value = line.partition("=")
        if not separator or key in fields:
            raise _BadFile("a line without '=' or a repeated key", st)
        fields[key] = value
    return fields


def _time_field(fields: dict[str, str], key: str) -> int:
    value = fields.get(key)
    if value is None or not _TIME.fullmatch(value):
        raise _BadFile(f"no valid '{key}' time")
    return int(value)


def _report_bad(path: str, error: _BadFile) -> None:
    st = error.st
    if st is None:
        try:
            st = os.lstat(path)
        except OSError:
            pass
    key: tuple = (error.reason,)
    if st is not None:
        key += (st.st_mtime_ns, st.st_size, st.st_ino)
    if _logged.get(path) != key:
        _logged[path] = key
        logger.warning("Ignoring %s: %s", path, error.reason)


def _read_notice(path: str) -> Notice | None:
    try:
        fields = _read_fields(path)
        if fields is None:
            _logged.pop(path, None)
            return None
        if "text" not in fields:
            raise _BadFile("no 'text' line")
        ends = _time_field(fields, "ends")
        hold_before = (
            _time_field(fields, "hold_before")
            if "hold_before" in fields
            else None
        )
    except _BadFile as e:
        _report_bad(path, e)
        return None
    _logged.pop(path, None)
    text = "".join(c for c in fields["text"] if c.isprintable())
    text = text.strip()[:MAX_NOTICE_TEXT]
    if not text or _now() >= ends:
        return None
    return Notice(text, ends, hold_before)


def current_notice() -> Notice | None:
    """The valid notice, or None. Never raises."""
    if _notice_file is None:
        return None
    try:
        return _read_notice(_notice_file)
    except Exception:
        logger.warning("Cannot read the restart notice", exc_info=True)
        return None


def add_notice(
    result: types.CallToolResult, *, text_block: bool
) -> types.CallToolResult:
    """Put the valid notice on ``result``, in place. Never raises."""
    try:
        notice = current_notice()
        if notice is None:
            return result
        if text_block:
            result.content.append(
                types.TextContent(
                    type="text", text=f"[notice: {notice.text}]"
                )
            )
        if isinstance(result.structured_content, dict):
            result.structured_content.setdefault(
                "server_notice", notice.text
            )
    except Exception:
        logger.warning("Cannot add the restart notice", exc_info=True)
    return result


# ---------------------------------------------------------------------------
# Holds
# ---------------------------------------------------------------------------


def _directory() -> str:
    """The holds directory; ``OSError`` if it cannot be used, so that it
    never reads as holding nothing."""
    if _holds_dir is None:
        raise OSError(errno.ENOENT, "no holds directory is configured")
    # Fails when it is missing or lacks search permission.
    os.stat(os.path.join(_holds_dir, "."))
    return _holds_dir


def _hold_path(hold_id: str) -> str:
    return os.path.join(_directory(), f"{hold_id}.hold")


def _read_hold(hold_id: str) -> Hold | None:
    path = _hold_path(hold_id)
    try:
        fields = _read_fields(path)
        if fields is None:
            _logged.pop(path, None)
            return None
        expires = _time_field(fields, "expires")
        taken = _time_field(fields, "taken")
        for key, limit in (
            ("holder", MAX_HOLDER),
            ("reason", MAX_REASON),
        ):
            value = fields.get(key, "")
            if not (
                value and value.isprintable() and len(value) <= limit
            ):
                raise _BadFile(f"no valid '{key}'")
    except _BadFile as e:
        _report_bad(path, e)
        return None
    _logged.pop(path, None)
    return Hold(
        hold_id, fields["holder"], fields["reason"], taken, expires
    )


def list_holds() -> list[Hold]:
    """The active holds, soonest to expire first; expired files are
    deleted. Raises ``OSError`` if the directory cannot be read."""
    now = _now()
    active = []
    for name in os.listdir(_directory()):
        match = _HOLD_NAME.fullmatch(name)
        if match is None:
            continue
        hold = _read_hold(match[1])
        if hold is None:
            continue
        if hold.expires > now:
            active.append(hold)
            continue
        try:
            os.unlink(_hold_path(hold.id))
        except OSError:
            pass
    return sorted(active, key=lambda hold: (hold.expires, hold.id))


def _write_hold(hold: Hold) -> bool:
    """Write ``hold``; False if its id is taken. A reader never sees half
    a file."""
    path = _hold_path(hold.id)
    if os.path.lexists(path):
        return False
    temporary = os.path.join(_directory(), f".{hold.id}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    for name in ("O_NOFOLLOW", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(temporary, flags, 0o644)
    except FileExistsError:
        return False
    try:
        with open(fd, "wb") as file:
            # The deploy script reads it, whatever the umask.
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o644)
            file.write(
                (
                    f"expires={hold.expires}\ntaken={hold.taken}\n"
                    f"holder={hold.holder}\nreason={hold.reason}\n"
                ).encode("utf-8")
            )
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return True


def take_hold(
    minutes: int, reason: str, holder: str
) -> tuple[Hold, int]:
    """A new hold and the minutes granted. The caller has checked the
    arguments. Synchronous, so two takes cannot interleave."""
    _directory()
    now = _now()
    notice = current_notice()
    if notice is not None and notice.hold_before is not None:
        if now >= notice.hold_before:
            raise RestartImminent(notice.ends)
        minutes = min(minutes, NOTICE_CAP_MINUTES)
    if len(list_holds()) >= MAX_HOLDS:
        raise TooManyHolds
    for _ in range(100):
        hold = Hold(
            secrets.token_hex(4),
            holder,
            reason,
            int(now),
            int(now) + minutes * 60,
        )
        if _write_hold(hold):
            break
    else:
        raise OSError(errno.EEXIST, "no free hold id")
    logger.info(
        "Restart hold %s taken by %s until %s",
        hold.id,
        holder,
        iso(hold.expires),
    )
    return hold, minutes


def is_hold_id(value: object) -> bool:
    return isinstance(value, str) and bool(_HOLD_ID.fullmatch(value))


def release_hold(hold_id: str) -> bool:
    """False if no active hold has this id."""
    if not is_hold_id(hold_id):
        return False
    hold = _read_hold(hold_id)
    if hold is None or hold.expires <= _now():
        return False
    try:
        os.unlink(_hold_path(hold_id))
    except FileNotFoundError:
        return False
    logger.info(
        "Restart hold %s released (holder %s)", hold_id, hold.holder
    )
    return True


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


def startup_warnings(
    holds_dir: str | None, notice_file: str | None
) -> list[str]:
    """What an operator should fix; nothing here stops the server."""
    warnings = []
    if holds_dir is not None and not (
        os.path.isdir(holds_dir)
        and os.access(holds_dir, os.W_OK | os.X_OK)
    ):
        warnings.append(
            f"restart_holds_dir {holds_dir} is missing, not a directory "
            "or not writable by this process; holds will fail"
        )
    if notice_file is not None:
        parent = os.path.dirname(notice_file)
        if os.access(parent, os.W_OK):
            warnings.append(
                f"The directory of restart_notice_file {notice_file} is "
                "writable by this process; only the operator should "
                "write the notice"
            )
        if os.path.exists(notice_file) and os.access(
            notice_file, os.W_OK
        ):
            warnings.append(
                f"restart_notice_file {notice_file} is writable by this "
                "process; only the operator should write it"
            )
    return warnings
