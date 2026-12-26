# Contributing

## Development

```bash
pip install -e ".[dev]" -c constraints/deploy.txt
pytest tests/ -v
```

Install with the constraints file, on the Python in `.python-version`:
`constraints/deploy.txt` is the one declared environment for the deployed
daemon, GitHub Actions and local development (Trac #262), and
`scripts/check_env.py` (the first step of `ci.sh` and of every CI job) fails
when the installed packages or the interpreter differ from it. To bump a
pin, edit the file, refresh the venv with the command above, run `ci.sh`
and commit. A weekly `Upstream (unconstrained)` workflow runs the suite
against the newest releases within `pyproject.toml`'s ranges (what a fresh
`pip install` gets) on the newest CPython 3.12 patch, and reports breakage
ahead of a bump. It does not exercise the exact pins (`ruff`, `pyright`),
which pip installs as `pyproject.toml` says. A weekly
`Advisories (pinned versions)` workflow scans `constraints/deploy.txt` and
the plugin's `constraints.txt` for published advisories; with
`osv-scanner` on `PATH`, `python scripts/scan_advisories.py` does the same
locally.

### The two CI halves

```bash
./ci.sh        # lint + offline tests + dual-binary build. Hermetic:
               # no credentials, no daemon, no network
./ci-live.sh   # the same suite with --run-live, against a real Trac
```

Both run their steps side by side (`scripts/ci_steps.sh`). Each step prints
one `PASS` or `FAIL` line when it ends, all of them run to the end, and a
failing step's log is then shown whole. The offline tests run on pytest worker
processes: half the CPUs by default, at least 2; set `CI_WORKERS` to change
it (`0` for none). The live tests of `ci-live.sh` always run in one process.

`ci.sh` is what GitHub Actions runs (same constraints and Python, checked
first), and it deliberately does **not** pass
`--run-live`, so every `@pytest.mark.live` test is skipped there. Those tests
are the only place this project exercises the real Trac substrate, so run
`ci-live.sh` too before deploying a change to a shared daemon. It needs
`TRAC_URL`, `TRAC_USERNAME` and `TRAC_PASSWORD` (see `.env.example`), and
without them it exits non-zero without running pytest — *not run* must not be
able to look like *passed*. An exported variable beats `.env`, so a wrapper can
supply the passwords from a secret store; a value that is still a
`pass:<entry>` reference is refused the same way.

The live rows write only to the `/trac_test` instance: by default the one on
`TRAC_URL`'s host and port. If that instance has its own origin, set
`TRAC_TEST_URL` (for example `http://trac.example.org:8001/trac_test`; the
path must end with `/trac_test`) and every live row follows it.
The test instance must require a login, and its `trac.ini` needs an
`[intertrac]` prefix `trac_test` naming the instance itself
(`trac_test.url` and `trac_test.title`); a redirect from that URL to
`TRAC_TEST_URL` is fine.

`ci.sh` runs the offline suite with `TRAC_*` scrubbed from the environment,
and `.env` is loaded only under `--run-live`. An offline test that needs
credentials therefore fails locally rather than only on Actions.

### Project Structure

```
src/trac_mcp_server/
  config.py       # Environment variable configuration
  core/           # Trac XML-RPC client, async utilities
  mcp/            # MCP server, tools, resources
  converters/     # Markdown <-> TracWiki conversion
  detection/      # Trac project-index scraping (for list_instances)
```
