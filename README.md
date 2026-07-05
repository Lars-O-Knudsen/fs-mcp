# fs-mcp

A filesystem MCP (Model Context Protocol) server exposing read/write/list/search
operations over a fixed set of directory roots on shared NAS storage, for use by
Claude (chat, Cowork, Code) via Streamable HTTP.

## Why

Replaces SMB-based file access, which proved unreliable (dropped sessions
mid-write, slow whole-file transfers). Runs inside the Servinfra LXD container,
where the shared storage is reached as local POSIX paths — every operation
executes locally on the server; only the request and its result travel the
network.

## Roots

| Root       | Path                          |
|------------|-------------------------------|
| `devops`   | `/share/devops`               |
| `services` | `/share/services`             |
| `infra`    | `/share/public/Infrastruktur` (Obsidian vault) |

Every tool call is scoped to one of these roots; path traversal outside the
root (`..`) is blocked.

## Tools

- `list_roots()` — list available roots and their absolute paths
- `list_dir(root, relpath="", recursive=False, pattern="")` — list directory
  contents, optionally recursive with a glob filter
- `read_file(root, relpath, offset=0, limit=0)` — read a file, optionally a
  line-range slice
- `write_file(root, relpath, content, mode)` — write a file; `mode`
  (`'overwrite'` | `'append'`) is mandatory, no default
- `replace_in_file(root, relpath, old, new, all=False)` — in-place string
  replace; refuses an ambiguous (non-unique) match unless `all=True`
- `search_content(root, pattern, relpath="", glob="*", context=0, max_results=200)`
  — regex grep across a subtree, returns file + line + text
- `move(root, src, dst)` — true rename within a root (preserves git history)
- `file_info(root, relpath)` — existence, type, size, mtime
- `delete(root, relpath)` / `list_trash(root)` / `restore(root, trash_path)` /
  `empty_trash(root)` — reversible delete via a per-root `.trash/`; only
  `empty_trash` is permanent

`.git`, `.trash`, and `.obsidian` are always excluded from recursive listing
and search.

## Safety model

- Deletes go to `.trash/` first; `empty_trash` is the only irreversible
  operation and should be confirmed with Lars before it's called.
- `write_file` requires an explicit `mode` — no silent default overwrite.
- `replace_in_file` fails on an ambiguous match by default, forcing a unique
  target for targeted edits.
- The server can edit its own source, so restarting it to pick up code
  changes is a manual, human-gated step — not exposed as a tool.

## Running

Runs as a systemd service on Servinfra, using the `fastmcp` Streamable HTTP
transport, listening on `0.0.0.0:8765` (endpoint at `/mcp`).

```bash
sudo systemctl restart fs-mcp
```

Claude Desktop on Windows connects via `mcp-remote --allow-http` (plain HTTP;
HTTPS via Caddy is deferred — see infra docs).

## Requirements

- Python 3
- `fastmcp`
