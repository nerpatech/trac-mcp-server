<p align="center">
  <img src="img/trac_mcp_server_banner_dark_1280.png" alt="trac-mcp-server banner" />
</p>

# trac-mcp-server

An MCP server that lets an AI assistant read and write Trac tickets, wiki pages, milestones and attachments, and search them, over the Model Context Protocol. Use it when your project already lives in Trac and you want an agent working there without a browser in the loop. TracWiki is stored byte-for-byte, so the text an agent writes is the text Trac keeps, and a write-time link check refuses a write that carries a broken link. One server can reach many Trac instances. The package also installs `trac-convert`, for converting between Markdown and TracWiki, and `trac-mcp`, for moving files to and from a remote server.

## Quick Start

Requires Python 3.10 or later.

```bash
pip install .
```

Set your Trac connection:

```bash
export TRAC_URL="https://trac.example.com"
export TRAC_USERNAME="your-username"
export TRAC_PASSWORD="your-password"
```

Run the server:

```bash
trac-mcp-server
```

> **Using auto-pm?** When trac-mcp-server is driven through auto-pm, auto-pm reads its connection settings from `.auto_pm/config.yml` in your project root (rather than the environment variables above). Run `auto-pm setup` in your project directory to generate the file; the resulting `.auto_pm/config.yml` carries `trac.url`, `trac.username`, a `${TRAC_PASSWORD}` reference, and component mappings.

## Usage

Add the server to Claude Code:

```bash
claude mcp add trac -e TRAC_URL=https://trac.example.com \
  -e TRAC_USERNAME=your-username \
  -e TRAC_PASSWORD=your-password \
  -- trac-mcp-server
```

Convert a Markdown file to TracWiki on the command line:

```bash
trac-convert --from md --to tracwiki < notes.md > notes.tw
```

Check a ticket comment's links without posting it (exit `0` the link check passed, `1` it refused, `6` it did not run):

```bash
trac-mcp ticket-comment 42 note.wiki --dry-run
```

### Documentation

- [Configuration](docs/reference/configuration.md): environment variables, YAML config, `.env`, MCP client setup (Claude Desktop and others), multiple instances
- [Tool Index](docs/reference/tool-index.md) and [MCP Tools](docs/reference/mcp-tools.md): every tool, with parameters and examples
- [CLI Reference](docs/reference/cli.md): `trac-mcp-server`, `trac-convert` and `trac-mcp`
- [Format Conversion](docs/reference/format-conversion.md): Markdown and TracWiki conversion rules
- [HTTP Transport](docs/reference/http-transport.md): serving MCP over streamable HTTP, auth, file access
- [Deployment](docs/deployment.md) and [Permissions](docs/permissions.md)
- [Troubleshooting](docs/reference/troubleshooting.md) and [Error Handling](docs/reference/error-handling.md)
- [Reference overview](docs/reference/overview.md): every reference page
- [Contributing](CONTRIBUTING.md): development setup, the two CI halves, project structure
- [Changelog](CHANGELOG.md)

## License

MIT — see [LICENSE](LICENSE).
