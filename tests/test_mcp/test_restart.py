"""The restart notice and the holds against a deploy (Trac
/trac_mcp_server #367): file formats, the notice reader, the hold store
and the three hold tools. Time moves through ``restart._now``."""

import json
import logging
import os
import stat
import threading
from unittest.mock import patch

import mcp.types as types
import pytest

from trac_mcp_server.mcp import restart
from trac_mcp_server.mcp.tools.restart_hold import RESTART_HOLD_SPECS

NOW = 1_800_000_000
NOW_ISO = "2027-01-15T08:00:00Z"


class Clock:
    def __init__(self):
        self.now = float(NOW)

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(restart, "_now", clock)
    return clock


@pytest.fixture
def holds(tmp_path):
    path = tmp_path / "holds"
    path.mkdir()
    return path


@pytest.fixture
def notice(tmp_path):
    path = tmp_path / "root" / "notice"
    path.parent.mkdir()
    return path


@pytest.fixture(autouse=True)
def configured(clock, holds, notice):
    restart.configure(str(holds), str(notice))
    yield
    restart.configure(None, None)


def write_notice(path, text="deploy soon", ends=NOW + 600, extra=""):
    path.write_text(f"text={text}\nends={ends}\n{extra}", "utf-8")


async def call(tool, **args):
    spec = next(s for s in RESTART_HOLD_SPECS if s.tool.name == tool)
    return await spec.handler(None, args)  # pyright: ignore[reportArgumentType]


async def take(minutes=30, reason="batch of writes", holder="t1 s1 m1"):
    return await call(
        "restart_hold_take",
        minutes=minutes,
        reason=reason,
        holder=holder,
    )


def text_of(result):
    return "\n".join(block.text for block in result.content)


def error_type(result):
    assert result.is_error
    return text_of(result).split("(")[1].split(")")[0]


def returns_without_a_writer(fifo, function):
    """``function()``, failing instead of hanging if it blocks on ``fifo``."""
    results = []
    thread = threading.Thread(
        target=lambda: results.append(function()), daemon=True
    )
    thread.start()
    thread.join(5)
    blocked = thread.is_alive()
    if blocked:
        os.close(os.open(fifo, os.O_WRONLY))
        thread.join(5)
    assert not blocked, "blocked opening a FIFO"
    return results[0]


# --- the notice -------------------------------------------------------


def test_notice_is_read_while_valid(clock, notice):
    write_notice(notice, extra=f"hold_before={NOW + 60}\nfuture=1\n")
    found = restart.current_notice()
    assert found is not None
    assert (found.text, found.ends, found.hold_before) == (
        "deploy soon",
        NOW + 600,
        NOW + 60,
    )
    clock.now = NOW + 600
    assert restart.current_notice() is None


def test_notice_text_is_cleaned_and_cut(notice):
    write_notice(notice, text="  a\u202eb\x1bc\rd=e  ")
    assert restart.current_notice().text == "abcd=e"  # pyright: ignore[reportOptionalMemberAccess]
    write_notice(notice, text="x" * 400)
    assert restart.current_notice().text == "x" * 300  # pyright: ignore[reportOptionalMemberAccess]
    write_notice(notice, text=" \u2028 ")
    assert restart.current_notice() is None


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"text=a\n",
        f"ends={NOW + 9}\n".encode(),
        f"text=a\nends={NOW + 9}\nbroken\n".encode(),
        f"text=a\ntext=b\nends={NOW + 9}\n".encode(),
        f"text=a\nends={NOW + 9}\r\n".encode(),
        b"text=a\nends=-1\n",
        b"text=a\nends=1800000009.5\n",
        b"text=a\nends=" + b"9" * 13 + b"\n",
        "text=a\nends=\u0661800000009\n".encode(),
        f"text=a\nends={NOW + 9}\nhold_before=soon\n".encode(),
        f"text=a\nends={NOW + 9}\nhold_before=\n".encode(),
        f"text=\xff\nends={NOW + 9}\n".encode("latin-1"),
        f"text=a\nends={NOW + 9}\nx={'y' * 4096}\n".encode(),
    ],
)
def test_a_malformed_notice_is_no_notice(notice, content, caplog):
    notice.write_bytes(content)
    with caplog.at_level(logging.WARNING):
        assert restart.current_notice() is None
        assert restart.current_notice() is None
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING


def test_a_changed_bad_notice_is_logged_again(notice, caplog):
    with caplog.at_level(logging.WARNING):
        notice.write_text("broken\n")
        restart.current_notice()
        notice.write_text("broken again\n")
        restart.current_notice()
    assert len(caplog.records) == 2


def test_a_notice_of_exactly_the_limit_is_read(notice):
    head = f"text=a\nends={NOW + 9}\nx=".encode()
    notice.write_bytes(
        head + b"y" * (restart.MAX_FILE_BYTES - len(head))
    )
    assert restart.current_notice() is not None


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory"])
def test_a_notice_that_is_not_a_regular_file(notice, kind, caplog):
    if kind == "symlink":
        real = notice.parent / "real"
        write_notice(real)
        notice.symlink_to(real)
    elif kind == "fifo":
        os.mkfifo(notice)
    else:
        notice.mkdir()
    with caplog.at_level(logging.WARNING):
        found = (
            returns_without_a_writer(notice, restart.current_notice)
            if kind == "fifo"
            else restart.current_notice()
        )
    assert found is None
    assert len(caplog.records) == 1


def test_a_missing_or_expired_notice_logs_nothing(notice, caplog):
    with caplog.at_level(logging.DEBUG):
        assert restart.current_notice() is None
        write_notice(notice, ends=NOW)
        assert restart.current_notice() is None
    assert not caplog.records


def test_no_setting_means_no_notice(notice):
    write_notice(notice)
    restart.configure(None, None)
    assert restart.current_notice() is None


def test_current_notice_never_raises(notice):
    write_notice(notice)
    with patch.object(os, "fstat", side_effect=RuntimeError("boom")):
        assert restart.current_notice() is None


# --- add_notice -------------------------------------------------------


def _result(structured=None, is_error=False):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text='{"a": 1}')],
        structured_content=structured,
        is_error=is_error,
    )


def test_add_notice_appends_the_last_block(notice):
    write_notice(notice)
    result = restart.add_notice(_result({"a": 1}), text_block=True)
    assert [b.text for b in result.content] == [  # pyright: ignore[reportAttributeAccessIssue]
        '{"a": 1}',
        "[notice: deploy soon]",
    ]
    assert result.structured_content == {
        "a": 1,
        "server_notice": "deploy soon",
    }


def test_add_notice_on_a_text_only_error(notice):
    write_notice(notice)
    result = restart.add_notice(_result(is_error=True), text_block=True)
    assert result.is_error
    assert result.structured_content is None
    assert text_of(result).endswith("\n[notice: deploy soon]")


def test_add_notice_keeps_an_existing_key(notice):
    write_notice(notice)
    result = restart.add_notice(
        _result({"server_notice": "mine"}), text_block=False
    )
    assert result.structured_content == {"server_notice": "mine"}
    assert len(result.content) == 1


def test_add_notice_without_a_notice_changes_nothing():
    before = _result({"a": 1}).model_dump()
    result = restart.add_notice(_result({"a": 1}), text_block=True)
    assert result.model_dump() == before


# --- holds ------------------------------------------------------------


def test_hold_specs():
    specs = {s.tool.name: s for s in RESTART_HOLD_SPECS}
    assert list(specs) == [
        "restart_hold_take",
        "restart_hold_release",
        "restart_hold_list",
    ]
    hints = {
        name: (
            spec.tool.annotations.read_only_hint,  # pyright: ignore[reportOptionalMemberAccess]
            spec.tool.annotations.destructive_hint,  # pyright: ignore[reportOptionalMemberAccess]
            spec.tool.annotations.idempotent_hint,  # pyright: ignore[reportOptionalMemberAccess]
            spec.tool.annotations.open_world_hint,  # pyright: ignore[reportOptionalMemberAccess]
        )
        for name, spec in specs.items()
    }
    assert hints["restart_hold_take"] == (False, False, False, False)
    assert hints["restart_hold_release"][:3] == (False, False, False)
    assert hints["restart_hold_list"][0] is True
    assert hints["restart_hold_list"][2] is True
    assert all(s.permissions == frozenset() for s in specs.values())
    schema = specs["restart_hold_take"].tool.input_schema
    assert schema["required"] == ["minutes", "reason", "holder"]
    props = schema["properties"]
    assert (
        props["minutes"]["minimum"],
        props["minutes"]["maximum"],
    ) == (
        1,
        60,
    )
    assert (
        props["reason"]["minLength"],
        props["reason"]["maxLength"],
    ) == (
        1,
        200,
    )
    assert (
        props["holder"]["minLength"],
        props["holder"]["maxLength"],
    ) == (
        1,
        100,
    )


async def test_take_writes_the_file(holds, caplog):
    old = os.umask(0o077)
    try:
        with caplog.at_level(logging.INFO):
            result = await take()
    finally:
        os.umask(old)
    data = result.structured_content
    assert not result.is_error
    assert data == {
        "message": text_of(result),
        "id": data["id"],
        "holder": "t1 s1 m1",
        "reason": "batch of writes",
        "taken": NOW,
        "expires": NOW + 1800,
        "taken_iso": NOW_ISO,
        "expires_iso": "2027-01-15T08:30:00Z",
        "limited": False,
        "minutes": 30,
    }
    assert data["id"] in text_of(result)
    assert os.listdir(holds) == [f"{data['id']}.hold"]
    path = holds / f"{data['id']}.hold"
    assert (
        path.read_bytes()
        == (
            f"expires={NOW + 1800}\ntaken={NOW}\n"
            "holder=t1 s1 m1\nreason=batch of writes\n"
        ).encode()
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert data["id"] in caplog.text
    assert "t1 s1 m1" in caplog.text


async def test_list_and_release(clock, notice, caplog):
    second = (await take(minutes=60, holder="late")).structured_content
    first = (await take(minutes=5, holder="early")).structured_content
    listed = (await call("restart_hold_list")).structured_content
    assert listed["notice"] is None
    assert listed["holds"] == [
        {
            key: hold[key]
            for key in (
                "id",
                "holder",
                "reason",
                "taken",
                "expires",
                "expires_iso",
            )
        }
        for hold in (first, second)
    ]
    write_notice(notice)
    listed = await call("restart_hold_list")
    assert listed.structured_content["notice"] == {
        "text": "deploy soon",
        "ends": NOW + 600,
        "ends_iso": "2027-01-15T08:10:00Z",
        "hold_before": None,
        "hold_before_iso": None,
    }
    assert first["id"] in text_of(listed)
    assert "deploy soon" in text_of(listed)

    with caplog.at_level(logging.INFO):
        released = await call("restart_hold_release", id=first["id"])
    assert released.structured_content == {
        "id": first["id"],
        "released": True,
    }
    assert first["id"] in caplog.text and "early" in caplog.text
    listed = (await call("restart_hold_list")).structured_content
    assert [h["id"] for h in listed["holds"]] == [second["id"]]
    again = await call("restart_hold_release", id=first["id"])
    assert error_type(again) == "not_found"


@pytest.mark.parametrize(
    "bad",
    ["", "zzzzzzzz", "ABCDEF12", "../../etc", "abcdef123", 5, None],
)
async def test_release_refuses_a_bad_id(bad):
    result = await call("restart_hold_release", id=bad)
    assert error_type(result) == "validation_error"


async def test_expiry(clock, holds):
    hold = (await take(minutes=1)).structured_content
    clock.now = NOW + 59
    listed = (await call("restart_hold_list")).structured_content
    assert [h["id"] for h in listed["holds"]] == [hold["id"]]
    clock.now = NOW + 60
    released = await call("restart_hold_release", id=hold["id"])
    assert error_type(released) == "not_found"
    listed = (await call("restart_hold_list")).structured_content
    assert listed["holds"] == []
    assert os.listdir(holds) == []


async def test_take_deletes_expired_holds(clock, holds):
    await take(minutes=1)
    clock.now = NOW + 61
    new = (await take()).structured_content
    assert os.listdir(holds) == [f"{new['id']}.hold"]


async def test_a_failing_delete_is_ignored(clock):
    await take(minutes=1)
    clock.now = NOW + 61
    with patch.object(os, "unlink", side_effect=PermissionError):
        listed = await call("restart_hold_list")
    assert listed.structured_content["holds"] == []


async def test_expiry_survives_a_restart(clock, holds, notice):
    hold = (await take(minutes=1)).structured_content
    restart.configure(None, None)
    restart.configure(str(holds), str(notice))
    listed = (await call("restart_hold_list")).structured_content
    assert [h["id"] for h in listed["holds"]] == [hold["id"]]
    clock.now = NOW + 60
    listed = (await call("restart_hold_list")).structured_content
    assert listed["holds"] == []


async def test_the_limit_of_20(clock):
    for _ in range(20):
        assert not (await take(minutes=1)).is_error
    assert error_type(await take()) == "too_many_holds"
    clock.now = NOW + 60
    assert not (await take()).is_error


async def test_the_cut_to_ten_minutes(notice):
    write_notice(notice, extra=f"hold_before={NOW + 1}\n")
    result = await take(minutes=60)
    data = result.structured_content
    assert (data["limited"], data["minutes"]) == (True, 10)
    assert data["expires"] == NOW + 600
    assert "limited to 10 minutes" in text_of(result)
    assert "restart is announced" in text_of(result)
    assert data["message"] == text_of(result)
    data = (await take(minutes=10)).structured_content
    assert (data["limited"], data["minutes"]) == (False, 10)


async def test_the_late_refusal(clock, notice, holds):
    write_notice(notice, extra=f"hold_before={NOW}\n")
    result = await take()
    assert error_type(result) == "restart_imminent"
    assert "2027-01-15T08:10:00Z" in text_of(result)
    assert "wait for the restart" in text_of(result).lower()
    assert os.listdir(holds) == []
    clock.now = NOW + 600
    assert not (await take()).is_error


async def test_a_notice_without_hold_before_limits_nothing(notice):
    write_notice(notice)
    assert (await take(minutes=60)).structured_content["minutes"] == 60


@pytest.mark.parametrize(
    "args",
    [
        {"minutes": 0},
        {"minutes": 61},
        {"minutes": True},
        {"minutes": 5.0},
        {"minutes": "5"},
        {"minutes": None},
        {"reason": ""},
        {"reason": "   "},
        {"reason": "x" * 201},
        {"reason": "a\nb"},
        {"reason": "a\u202eb"},
        {"reason": "a\u2028b"},
        {"reason": 5},
        {"holder": ""},
        {"holder": " "},
        {"holder": "x" * 101},
        {"holder": "a\x00b"},
        {"holder": "a\ud800"},
        {"holder": None},
    ],
)
async def test_take_checks_its_arguments(args, holds):
    result = await take(**args)
    assert error_type(result) == "validation_error"
    assert os.listdir(holds) == []


async def test_take_accepts_the_longest_texts():
    result = await take(
        reason="\u00e9" * 200, holder="\U0001f600" * 100
    )
    assert not result.is_error
    listed = (await call("restart_hold_list")).structured_content
    assert listed["holds"][0]["holder"] == "\U0001f600" * 100


async def test_a_collision_never_overwrites(holds):
    ids = iter(["aaaaaaaa", "aaaaaaaa", "bbbbbbbb"])
    with patch("secrets.token_hex", lambda n: next(ids)):
        await take(holder="first")
        second = (await take(holder="second")).structured_content
    assert second["id"] == "bbbbbbbb"
    assert "holder=first\n" in (holds / "aaaaaaaa.hold").read_text()


async def test_a_failed_write_leaves_nothing(holds):
    with patch.object(
        os, "replace", side_effect=OSError(28, "No space")
    ):
        result = await take()
    assert error_type(result) == "server_error"
    assert "No space" in text_of(result)
    assert os.listdir(holds) == []


async def use(tool, hold_id):
    if tool == "take":
        return await take()
    if tool == "release":
        return await call("restart_hold_release", id=hold_id)
    return await call("restart_hold_list")


TOOLS = ["take", "list", "release"]


@pytest.mark.parametrize("tool", TOOLS)
async def test_a_missing_directory_is_a_server_error(
    tmp_path, notice, tool
):
    restart.configure(str(tmp_path / "gone"), str(notice))
    result = await use(tool, "0123abcd")
    assert error_type(result) == "server_error"
    assert "No such file or directory" in text_of(result)
    assert not (tmp_path / "gone").exists()


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="needs POSIX permissions that apply to this user",
)
@pytest.mark.parametrize("tool", TOOLS)
async def test_a_directory_without_search_permission_is_a_server_error(
    holds, tool
):
    hold_id = (await take()).structured_content["id"]
    holds.chmod(0o444)
    try:
        result = await use(tool, hold_id)
    finally:
        holds.chmod(0o755)
    assert error_type(result) == "server_error"
    assert "Permission denied" in text_of(result)
    assert os.listdir(holds) == [f"{hold_id}.hold"]


async def test_an_unusable_directory_is_checked_before_the_notice(
    tmp_path, notice
):
    write_notice(notice, extra=f"hold_before={NOW}\n")
    restart.configure(str(tmp_path / "gone"), str(notice))
    assert error_type(await take()) == "server_error"


GOOD = f"expires={NOW + 60}\ntaken={NOW}\nholder=h\nreason=r\n"


@pytest.mark.parametrize(
    "content",
    [
        "broken\n",
        GOOD.replace("reason=r\n", ""),
        GOOD.replace(f"expires={NOW + 60}", "expires=x"),
        GOOD.replace(f"taken={NOW}", "taken="),
        GOOD.replace("holder=h", "holder="),
        GOOD.replace("holder=h", "holder=" + "h" * 101),
        GOOD.replace("holder=h", "holder=a\x1bb"),
        GOOD.replace("reason=r", "reason=a\tb"),
        GOOD.replace("reason=r", "reason=" + "r" * 201),
        GOOD + "x=" + "y" * 4096 + "\n",
    ],
)
async def test_a_malformed_hold_is_left_alone(holds, content, caplog):
    path = holds / "0123abcd.hold"
    path.write_text(content)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            listed = await call("restart_hold_list")
            assert listed.structured_content["holds"] == []
    assert len(caplog.records) == 1
    released = await call("restart_hold_release", id="0123abcd")
    assert error_type(released) == "not_found"
    assert path.exists()


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
async def test_a_hold_that_is_not_a_regular_file(holds, tmp_path, kind):
    path = holds / "0123abcd.hold"
    if kind == "symlink":
        real = tmp_path / "real"
        real.write_text(GOOD)
        path.symlink_to(real)
    else:
        os.mkfifo(path)
    listed = (
        returns_without_a_writer(path, restart.list_holds)
        if kind == "fifo"
        else restart.list_holds()
    )
    assert listed == []


async def test_other_names_are_ignored(holds, caplog):
    for name in (
        ".0123abcd.tmp",
        "0123abcd",
        "0123ABCD.hold",
        "x.hold",
    ):
        (holds / name).write_text(GOOD)
    with caplog.at_level(logging.WARNING):
        listed = await call("restart_hold_list")
    assert listed.structured_content["holds"] == []
    assert not caplog.records
    assert len(os.listdir(holds)) == 4


async def test_a_hand_written_hold_is_listed(holds):
    (holds / "0123abcd.hold").write_text(GOOD + "extra=1\n")
    listed = (await call("restart_hold_list")).structured_content
    assert listed["holds"][0]["id"] == "0123abcd"
    json.dumps(listed)


# --- startup warnings -------------------------------------------------


def test_no_warnings_for_nothing_set():
    assert restart.startup_warnings(None, None) == []


@pytest.mark.parametrize("kind", ["missing", "file", "unwritable"])
def test_warnings_for_the_holds_directory(tmp_path, kind):
    path = tmp_path / "h"
    if kind == "file":
        path.write_text("")
    elif kind == "unwritable":
        path.mkdir()
    with patch.object(os, "access", return_value=kind != "unwritable"):
        warnings = restart.startup_warnings(str(path), None)
    assert len(warnings) == 1 and str(path) in warnings[0]
    assert path.exists() == (kind != "missing")


def test_a_usable_holds_directory_gives_no_warning(holds):
    assert restart.startup_warnings(str(holds), None) == []


@pytest.mark.parametrize(
    "writable, expected",
    [(set(), 0), ({"dir"}, 1), ({"file"}, 1), ({"dir", "file"}, 2)],
)
@pytest.mark.parametrize("present", [True, False])
def test_warnings_for_the_notice_file(
    notice, writable, expected, present
):
    if present:
        write_notice(notice)
    elif "file" in writable:
        expected -= 1
    paths = {"dir": str(notice.parent), "file": str(notice)}
    allowed = {paths[name] for name in writable}

    def access(path, mode):
        assert mode == os.W_OK
        return str(path) in allowed

    with patch.object(os, "access", access):
        warnings = restart.startup_warnings(None, str(notice))
    assert len(warnings) == expected
    assert notice.exists() == present
