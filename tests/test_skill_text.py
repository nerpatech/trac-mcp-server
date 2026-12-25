"""What the ``trac-tickets`` skill says, held to the code (Trac
/trac_mcp_server #340).

Each checker takes the text and returns what is wrong with it, so that
each can be shown to report a planted mistake.
"""

import ast
import re
import shlex
from pathlib import Path

import pytest
from mcp.extensions.skills._frontmatter import parse_frontmatter

from trac_mcp_server.cli import client as cli
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.core.client import MAX_COMMENT_CHARS
from trac_mcp_server.mcp.server import advertised_specs
from trac_mcp_server.mcp.tools import build_error_response

SRC = Path(__file__).resolve().parents[1] / "src" / "trac_mcp_server"
SKILL_DIR = SRC / "skills" / "trac-tickets"
SKILL = SKILL_DIR / "SKILL.md"
SYNTAX = SKILL_DIR / "references" / "tracwiki-syntax.md"
BOTH = [
    pytest.param(SKILL, id="SKILL"),
    pytest.param(SYNTAX, id="tracwiki-syntax"),
]

SCHEMAS = {
    spec.tool.name: spec.tool.input_schema["properties"]
    for spec in advertised_specs(ServerConfig(), [])
}

#: Error and warning codes the text may name.
CODES = {
    "link_check_failed",
    "timeout_ticket_created",
    "version_conflict",
    "write_outcome_unknown",
}
#: Parameters named outside a call: name -> a tool that takes it.
PARAMETERS = {
    "base_ts": "ticket_update",
    "ticket_type": "ticket_create",
}
#: Result fields: name -> the source file that writes it.
RESULT_FIELDS = {
    "comment_stored_matches": "mcp/tools/ticket_write.py",
}

_SNAKE = re.compile(r"[a-z]+(_[a-z]+)+")
_CALL = re.compile(r"[A-Za-z_]\w*\(.*\)")


def _prose(text: str) -> str:
    """``text`` without its fenced blocks."""
    return re.sub(r"(?ms)^```.*?^```$", "", text)


def _spans(text: str) -> list[str]:
    """The inline code spans of ``text``."""
    return [
        match[2].strip()
        for line in _prose(text).splitlines()
        for match in re.finditer(r"(`+)(.+?)\1", line)
    ]


def _strings(path: Path) -> set[str]:
    """The string constants of one Python file."""
    return {
        node.value
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
    }


SOURCE_STRINGS = set().union(*(_strings(p) for p in SRC.rglob("*.py")))


def check_calls(text: str) -> list[str]:
    """Every ``name(arg=...)`` names a real tool and real arguments."""
    problems = []
    for span in _spans(text):
        if not _CALL.fullmatch(span):
            continue
        try:
            call = ast.parse(span, mode="eval").body
        except SyntaxError:
            problems.append(f"{span}: does not parse")
            continue
        if not isinstance(call, ast.Call) or not isinstance(
            call.func, ast.Name
        ):
            problems.append(f"{span}: not a call of a tool")
            continue
        name = call.func.id
        if name not in SCHEMAS:
            problems.append(f"{name}: no such tool")
            continue
        if call.args:
            problems.append(f"{span}: positional argument")
        for keyword in call.keywords:
            prop = SCHEMAS[name].get(keyword.arg)
            if prop is None:
                problems.append(f"{name}: no argument {keyword.arg}")
            elif (
                "enum" in prop
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value not in prop["enum"]
            ):
                problems.append(
                    f"{name}: {keyword.arg} is not {keyword.value.value}"
                )
    return problems


def check_names(text: str) -> list[str]:
    """Every backticked ``snake_case`` word is something that exists."""
    problems = []
    for span in _spans(text):
        if not _SNAKE.fullmatch(span) or span in SCHEMAS:
            continue
        if span in CODES:
            if span not in SOURCE_STRINGS:
                problems.append(f"{span}: the code never says it")
        elif span in PARAMETERS:
            if span not in SCHEMAS[PARAMETERS[span]]:
                problems.append(f"{span}: not a parameter")
        elif span in RESULT_FIELDS:
            if span not in _strings(SRC / RESULT_FIELDS[span]):
                problems.append(f"{span}: not a result field")
        else:
            problems.append(f"{span}: unknown name")
    return problems


def _options() -> set[str]:
    """Every option string of ``trac-mcp``, as written in full."""
    parsers = [cli.build_parser()]
    options: set[str] = set()
    while parsers:
        for action in parsers.pop()._actions:
            options.update(action.option_strings)
            if isinstance(action.choices, dict):
                parsers.extend(action.choices.values())
    return options


def check_commands(text: str) -> list[str]:
    """Every ``sh`` line parses, and every named option exists. argparse
    takes abbreviations, so options are also compared in full."""
    problems = []
    options = _options()
    lines = [
        line
        for block in re.findall(r"(?ms)^```sh\n(.*?)^```$", text)
        for line in block.splitlines()
        if line.strip()
    ]
    for line in lines:
        command, *args = shlex.split(line)
        assert command == "trac-mcp", line
        unknown = [
            a for a in args if a.startswith("--") and a not in options
        ]
        problems.extend(f"{a}: no such option" for a in unknown)
        if unknown:
            continue
        try:
            cli.build_parser().parse_args(args)
        except SystemExit:
            problems.append(f"{line}: does not parse")
    for span in _spans(text):
        if span.startswith("--") and span.split()[0] not in options:
            problems.append(f"{span.split()[0]}: no such option")
    return problems


@pytest.mark.parametrize("path", BOTH)
def test_the_tool_calls(path):
    assert check_calls(path.read_text()) == []


@pytest.mark.parametrize("path", BOTH)
def test_the_names(path):
    assert check_names(path.read_text()) == []


@pytest.mark.parametrize("path", BOTH)
def test_the_commands(path):
    assert check_commands(path.read_text()) == []


def test_there_is_something_to_check():
    text = SKILL.read_text()
    assert "ticket_update(" in text
    assert text.count("\ntrac-mcp ") == 11


def test_the_exit_code_table():
    rows = re.findall(r"(?m)^\| (\d+) \|", SKILL.read_text())
    assert [int(code) for code in rows] == [0, 1, 2, 3, 4, 5, 6]
    assert [
        cli.EXIT_OK,
        cli.EXIT_TOOL_ERROR,
        cli.EXIT_USAGE_ERROR,
        cli.EXIT_CONNECT_ERROR,
        cli.EXIT_STORED_INCOMPLETE,
        cli.EXIT_SENT_OUTCOME_UNKNOWN,
        cli.EXIT_UNCHECKED,
    ] == [0, 1, 2, 3, 4, 5, 6]


def test_the_ticket_refs_line_exists():
    assert "`Ticket refs` line" in SKILL.read_text()
    source = _strings(SRC / "mcp/tools/render_check.py")
    assert any(s.startswith("Ticket refs") for s in source)


def test_which_commands_have_dry_run():
    (commands,) = [
        action.choices
        for action in cli.build_parser()._actions
        if isinstance(action.choices, dict)
    ]
    with_it = {
        name
        for name, parser in commands.items()
        if "--dry-run" in parser._option_string_actions
    }
    # The commands that write a ticket or a wiki page.
    assert with_it == {
        "ticket-comment",
        "ticket-comment-edit",
        "ticket-create",
        "ticket-describe",
        "wiki-push",
    }
    assert set(commands) - with_it == {
        "attach-get",
        "attach-put",
        "detect-format",
        "ticket-pull",
        "wiki-pull",
    }
    assert (
        "The commands that write a ticket or a wiki page have it, "
        "`attach-put` does not." in SKILL.read_text()
    )


# Trac /trac_mcp_server #334 will change this exit code. The sentence in
# SKILL.md then goes, and this test with it.
def test_ticket_create_exits_1_on_a_created_ticket_timeout(
    monkeypatch, tmp_path
):
    async def timed_out(url, token, name, arguments):
        assert name == "ticket_create"
        return build_error_response(
            "timeout_ticket_created", "timed out", "Do NOT retry"
        )

    monkeypatch.setattr(cli, "call_tool", timed_out)
    body = tmp_path / "body.txt"
    body.write_text("text\n")
    code = cli.main(
        [
            "--url",
            "http://trac.invalid/mcp",
            "ticket-create",
            "--summary",
            "Title",
            "--description-file",
            str(body),
        ],
        cwd=tmp_path,
        environ={},
        home=tmp_path,
    )
    assert code == 1
    assert (
        "One exception: `ticket-create` exits 1 with "
        "`timeout_ticket_created` although the ticket exists. Do not "
        "send it again." in SKILL.read_text()
    )


def test_the_comment_limit():
    assert re.findall(r"([\d,]+) characters", SKILL.read_text()) == [
        f"{MAX_COMMENT_CHARS:,}"
    ]


def test_frontmatter_and_size():
    frontmatter = parse_frontmatter(SKILL.read_bytes())
    assert frontmatter["name"] == SKILL.parent.name
    assert len(frontmatter["description"]) <= 300
    assert len(SKILL.read_bytes()) <= 8 * 1024


@pytest.mark.parametrize("path", BOTH)
def test_nothing_internal(path):
    text = path.read_text()
    assert re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text) == []
    names = "auto_pm|nerpa|rookery|kp" + "oxa|agent_rpc|scopemate"
    assert re.findall(f"(?i){names}", text) == []


def test_relative_links_are_shipped_files():
    text = re.sub(r"`[^`\n]*`", "", _prose(SKILL.read_text()))
    links = [
        target
        for target in re.findall(r"\]\(([^)]+)\)", text)
        if not re.match(r"https?://|#", target)
    ]
    assert links == ["references/tracwiki-syntax.md"]
    for target in links:
        assert (SKILL_DIR / target).is_file()
        assert (SKILL_DIR / target).resolve().is_relative_to(SKILL_DIR)


# -- each checker reports a planted mistake ------------------------------


@pytest.mark.parametrize(
    ("check", "planted", "reported"),
    [
        (
            check_calls,
            "`ticket_gett(ticket_id=1)`",
            "ticket_gett: no such tool",
        ),
        (
            check_calls,
            "`ticket_get(ticket=1)`",
            "ticket_get: no argument ticket",
        ),
        (check_names, "`wiki_gett`", "wiki_gett: unknown name"),
        (check_names, "`no_such_code`", "no_such_code: unknown name"),
        (check_commands, "`--nope`", "--nope: no such option"),
        (
            check_commands,
            "```sh\ntrac-mcp ticket-pull 42 out.txt --comm 5\n```",
            "--comm: no such option",
        ),
        (
            check_commands,
            "```sh\ntrac-mcp ticket-pull out.txt\n```",
            "trac-mcp ticket-pull out.txt: does not parse",
        ),
    ],
)
def test_a_planted_mistake_is_reported(check, planted, reported):
    text = f"{SKILL.read_text()}\n{planted}\n"
    before = check(SKILL.read_text())
    assert check(text) == [*before, reported]
