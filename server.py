"""fs-mcp — a filesystem MCP server for Lars's shared storage.

Overview
--------
This server exposes read/write/list/search operations over a small, fixed
set of directory roots living on the NAS (Servante), reached from inside the
Servinfra LXD container where the files are local POSIX paths. It exists to
replace the SMB-based file access that proved unreliable (dropped sessions
mid-write, slow whole-file transfers): here every operation runs locally on
the server, and only the request and its result travel the network.

It is reachable from all three Claude surfaces (chat, Cowork, Code) because
it speaks Streamable HTTP on the LAN rather than relying on a client-local
transport. On the Windows side, Claude Desktop bridges to it via
`mcp-remote`.

Roots
-----
Every operation takes a `root` naming one of three trees; nothing outside
these can be reached (see `_resolve`, which blocks '..' escapes):
    devops    -> /share/devops
    services  -> /share/services
    infra     -> /share/public/Infrastruktur   (the Obsidian vault)

Safety model
------------
- Deletes are reversible: `delete` moves items to a per-root `.trash/`
  recycle bin; `restore` brings them back; `empty_trash` is the only
  irreversible removal and is meant to be confirmed with Lars first.
- `write_file` requires an explicit `mode` (no default) so an overwrite is
  always a deliberate choice.
- `replace_in_file` refuses an ambiguous match by default.
- The server can edit its own source, so restarting it to pick up code
  changes is intentionally a manual, human-gated step (systemctl on
  Servinfra) — it is not exposed as a tool.

About FastMCP
-------------
FastMCP is the Python framework used here. Each `@mcp.tool`-decorated
function becomes an MCP tool automatically: its name, parameters, type
hints and docstring are turned into the tool schema that clients discover,
so the docstrings below are the actual usage documentation the model sees.
`mcp.run(transport="http", ...)` starts the Streamable HTTP server; the
endpoint is served at /mcp on the configured host and port.
"""

from datetime import datetime
from pathlib import Path
import re
import shutil

from fastmcp import FastMCP

# The three permitted roots. Every path handled by this server must resolve
# to a location inside one of these trees.
ROOTS = {
    "devops": Path("/share/devops"),
    "services": Path("/share/services"),
    "infra": Path("/share/public/Infrastruktur"),
}

# Name of the recycle-bin directory created at the top of each root.
TRASH_DIRNAME = ".trash"

# Directory names skipped by recursive operations (listing, glob, search),
# so results aren't drowned in version-control and editor metadata.
EXCLUDED_DIRS = {".git", ".trash", ".obsidian"}

mcp = FastMCP(name="fs-mcp")


def _resolve(root: str, relpath: str) -> Path:
    """Resolve a (root, relative path) pair to an absolute path safely.

    The resolved path is verified to stay inside the named root, which
    blocks directory-traversal escapes via '..'.

    Args:
        root:
            One of the keys in ROOTS ('devops', 'services', 'infra').
        relpath:
            Path relative to that root. Empty means the root itself.

    Returns:
        The absolute, resolved Path.

    Raises:
        ValueError:
            If the root is unknown, or the resulting path would fall
            outside the root.
    """
    if root not in ROOTS:
        raise ValueError(f"Unknown root: {root!r}. Valid: {', '.join(ROOTS)}")
    base = ROOTS[root]
    target = (base / relpath).resolve()
    if base.resolve() not in target.parents and target != base.resolve():
        raise ValueError(f"Path outside root {root!r}: {relpath!r}")
    return target


def _trash_base(root: str) -> Path:
    """Return the recycle-bin directory (.trash) for a given root."""
    return ROOTS[root].resolve() / TRASH_DIRNAME


def _is_in_trash(path: Path, root: str) -> bool:
    """Return True if the resolved path lives inside the root's recycle bin."""
    trash = _trash_base(root)
    return trash == path or trash in path.parents


@mcp.tool
def list_roots() -> dict:
    """List the available roots and their absolute paths.

    Returns:
        A mapping of root name to absolute filesystem path.
    """
    return {name: str(p) for name, p in ROOTS.items()}


@mcp.tool
def list_dir(root: str, relpath: str = "", recursive: bool = False, pattern: str = "") -> list[dict]:
    """List the contents of a directory under a root.

    In non-recursive mode, each entry is reported by its `name`. In
    recursive mode, each entry is reported by its `path` relative to the
    root. Version-control and editor metadata directories (.git, .trash,
    .obsidian) are always skipped.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        relpath:
            Directory to list, relative to the root. Empty means the root
            itself.
        recursive:
            If True, walk the entire subtree instead of just the immediate
            directory.
        pattern:
            Optional glob pattern matched against the filename (e.g.
            '*.md'). When set, only matching files are returned; directories
            are omitted.

    Returns:
        A list of entries. Each is a dict with 'type' ('file' or 'dir') and
        'size' (bytes for files, None for directories), plus either 'name'
        (non-recursive) or 'path' relative to the root (recursive).

    Raises:
        ValueError:
            If the target is not a directory.
    """
    target = _resolve(root, relpath)
    if not target.is_dir():
        raise ValueError(f"Not a directory: {relpath!r}")
    base = ROOTS[root].resolve()

    def matches(entry: Path) -> bool:
        return not pattern or entry.match(pattern)

    out = []
    if recursive:
        for entry in sorted(target.rglob("*")):
            if any(part in EXCLUDED_DIRS for part in entry.relative_to(base).parts):
                continue
            is_file = entry.is_file()
            if pattern and not (is_file and matches(entry)):
                continue
            out.append({
                "path": str(entry.relative_to(base)),
                "type": "file" if is_file else "dir",
                "size": entry.stat().st_size if is_file else None,
            })
    else:
        for entry in sorted(target.iterdir()):
            if entry.name in EXCLUDED_DIRS:
                continue
            is_file = entry.is_file()
            if pattern and not (is_file and matches(entry)):
                continue
            out.append({
                "name": entry.name,
                "type": "file" if is_file else "dir",
                "size": entry.stat().st_size if is_file else None,
            })
    return out


@mcp.tool
def read_file(root: str, relpath: str, offset: int = 0, limit: int = 0) -> str:
    """Read the contents of a text file, optionally a line-range slice.

    Reading happens locally on the server; with offset/limit only the
    requested slice travels back over the network, which matters for large
    files where pulling the whole thing would be wasteful.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        relpath:
            Path to the file, relative to the root.
        offset:
            Zero-based line number to start from. 0 means the first line.
        limit:
            Maximum number of lines to return. 0 means read to the end of
            the file. Combined with offset this yields the slice
            [offset : offset + limit].

    Returns:
        The file contents, or the selected slice, as a single string.

    Raises:
        ValueError:
            If the target is not a file.
    """
    target = _resolve(root, relpath)
    if not target.is_file():
        raise ValueError(f"Not a file: {relpath!r}")
    if offset == 0 and limit == 0:
        return target.read_text(encoding="utf-8")
    lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
    end = offset + limit if limit > 0 else len(lines)
    return "".join(lines[offset:end])


@mcp.tool
def write_file(root: str, relpath: str, content: str, mode: str) -> dict:
    """Write a text file. `mode` is mandatory to prevent accidental overwrites.

    There is deliberately no default mode: the caller must state intent on
    every write. Intermediate directories are created as needed.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        relpath:
            Path to the file, relative to the root.
        content:
            The text to write.
        mode:
            Required. Either:
              'overwrite' — create the file, or replace its contents fully.
              'append'    — add content to the end of the file, creating it
                            first if it does not yet exist.

    Returns:
        A dict with 'ok', 'path', the 'mode' used, and 'bytes' written.

    Raises:
        ValueError:
            If mode is neither 'overwrite' nor 'append'.
    """
    if mode not in ("overwrite", "append"):
        raise ValueError(f"mode must be 'overwrite' or 'append', got {mode!r}")
    target = _resolve(root, relpath)
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode == "append":
        with target.open("a", encoding="utf-8") as f:
            f.write(content)
    else:
        target.write_text(content, encoding="utf-8")
    return {"ok": True, "path": str(target), "mode": mode, "bytes": len(content.encode("utf-8"))}


@mcp.tool
def replace_in_file(root: str, relpath: str, old: str, new: str, all: bool = False) -> dict:
    """Replace occurrences of `old` with `new` inside a text file, in place.

    Only the search/replace strings travel over the network; the file is
    read and rewritten locally on the server, avoiding a whole-file
    round-trip for a small edit.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        relpath:
            Path to the file, relative to the root.
        old:
            The exact substring to search for.
        new:
            The replacement substring.
        all:
            Match discipline. When False (default), `old` must occur exactly
            once: if it is found zero times or more than once, the operation
            fails and the file is left untouched, forcing a unique,
            unambiguous match for targeted edits. When True, every
            occurrence is replaced deliberately.

    Returns:
        A dict with 'ok', 'path', and 'replacements' (the number of
        substitutions made).

    Raises:
        ValueError:
            If the target is not a file, the pattern is not found, or the
            pattern is ambiguous (found more than once) while all=False.
    """
    target = _resolve(root, relpath)
    if not target.is_file():
        raise ValueError(f"Not a file: {relpath!r}")

    text = target.read_text(encoding="utf-8")
    count = text.count(old)
    if count == 0:
        raise ValueError(f"Pattern not found: {old!r}")
    if not all and count > 1:
        raise ValueError(
            f"Pattern found {count} times; refusing ambiguous replace. "
            f"Add more context to make it unique, or set all=True."
        )

    replaced = text.replace(old, new)
    target.write_text(replaced, encoding="utf-8")
    n = count if all else 1
    return {"ok": True, "path": str(target), "replacements": n}


@mcp.tool
def search_content(root: str, pattern: str, relpath: str = "", glob: str = "*",
                   context: int = 0, max_results: int = 200) -> list[dict]:
    """Search file contents with a regex, returning file + line number + line.

    The search runs locally on the server (a server-side grep); only the
    matching lines travel back over the network, which makes finding things
    across the tree far cheaper than reading each file in full.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        pattern:
            A regular expression, tested against each line.
        relpath:
            Subtree to search under, relative to the root. Empty means the
            whole root.
        glob:
            Filename filter (default '*'; e.g. '*.md' to search only
            Markdown files).
        context:
            Number of lines of surrounding context to include before and
            after each match. 0 means the matching line only.
        max_results:
            Upper bound on the number of matches returned, protecting
            against overly broad patterns. The search stops once this many
            hits are collected.

    Returns:
        A list of matches. Each is a dict with 'path' (relative to the
        root), 'line' (1-based line number) and 'text' (the matching line).
        When context > 0, a 'context' list of surrounding lines is included.

    Raises:
        ValueError:
            If the regex is invalid, or the search root is not a directory.

    Notes:
        Skips .git/.trash/.obsidian and any file that is not valid UTF-8
        text.
    """
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise ValueError(f"Invalid regex: {e}")

    base = ROOTS[root].resolve()
    start = _resolve(root, relpath)
    if not start.is_dir():
        raise ValueError(f"Not a directory: {relpath!r}")

    out = []
    for entry in sorted(start.rglob(glob)):
        if not entry.is_file():
            continue
        if any(part in EXCLUDED_DIRS for part in entry.relative_to(base).parts):
            continue
        try:
            lines = entry.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for i, line in enumerate(lines):
            if rx.search(line):
                hit = {
                    "path": str(entry.relative_to(base)),
                    "line": i + 1,
                    "text": line,
                }
                if context > 0:
                    lo = max(0, i - context)
                    hi = min(len(lines), i + context + 1)
                    hit["context"] = lines[lo:hi]
                out.append(hit)
                if len(out) >= max_results:
                    return out
    return out


@mcp.tool
def move(root: str, src: str, dst: str) -> dict:
    """Move or rename a file or directory within a root (a true rename).

    Preferable to a write+delete pair: it preserves the inode and keeps git
    history intact across a rename. Both paths must be within the same root.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        src:
            Existing source path, relative to the root.
        dst:
            Destination path, relative to the root. Must not already exist.

    Returns:
        A dict with 'ok', 'from' and 'to' (both relative to the root).

    Raises:
        ValueError:
            If the source does not exist, or the destination is already
            occupied.
    """
    source = _resolve(root, src)
    dest = _resolve(root, dst)
    if not source.exists():
        raise ValueError(f"Source does not exist: {src!r}")
    if dest.exists():
        raise ValueError(f"Destination already exists: {dst!r}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(dest))
    base = ROOTS[root].resolve()
    return {
        "ok": True,
        "from": str(source.relative_to(base)),
        "to": str(dest.relative_to(base)),
    }


@mcp.tool
def file_info(root: str, relpath: str) -> dict:
    """Return metadata about a file or directory.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        relpath:
            Path to inspect, relative to the root.

    Returns:
        A dict. If the path does not exist: {'exists': False, 'path': ...}.
        Otherwise 'exists' is True and the dict also has 'type' ('file' or
        'dir'), 'size' in bytes, and 'modified' (mtime as a POSIX
        timestamp).
    """
    target = _resolve(root, relpath)
    if not target.exists():
        return {"exists": False, "path": str(target)}
    st = target.stat()
    return {
        "exists": True,
        "path": str(target),
        "type": "dir" if target.is_dir() else "file",
        "size": st.st_size,
        "modified": st.st_mtime,
    }


@mcp.tool
def delete(root: str, relpath: str) -> dict:
    """Move a file or directory to the root's recycle bin (.trash).

    This is a reversible delete. The original path (relative to the root) is
    mirrored inside the recycle bin so the item can be restored to exactly
    where it came from. On a name collision in the bin, a timestamp suffix
    is appended so nothing already trashed is overwritten. Use `restore` to
    undo, or `empty_trash` to remove permanently.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        relpath:
            Path to delete, relative to the root.

    Returns:
        A dict with 'ok', 'trashed' (the original relative path) and
        'trash_path' (where it now lives inside the bin, relative to the
        root).

    Raises:
        ValueError:
            If the path does not exist, is already inside the recycle bin,
            or is the root itself.
    """
    target = _resolve(root, relpath)
    if not target.exists():
        raise ValueError(f"Path does not exist: {relpath!r}")
    if _is_in_trash(target, root):
        raise ValueError("Path is already in the recycle bin.")
    if target == ROOTS[root].resolve():
        raise ValueError("Refusing to delete the root itself.")

    # Mirror the original relative path inside the recycle bin.
    rel = target.relative_to(ROOTS[root].resolve())
    dest = _trash_base(root) / rel
    if dest.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = dest.with_name(f"{dest.name}.{stamp}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(target), str(dest))
    return {
        "ok": True,
        "trashed": str(rel),
        "trash_path": str(dest.relative_to(ROOTS[root].resolve())),
    }


@mcp.tool
def list_trash(root: str) -> list[dict]:
    """List items currently in the root's recycle bin (recursive).

    Args:
        root:
            One of 'devops', 'services', 'infra'.

    Returns:
        A list of entries, each a dict with 'trash_path' (relative to the
        bin), 'size' in bytes, and 'deleted' (mtime as a POSIX timestamp).
        An empty list if the bin does not exist or is empty.
    """
    trash = _trash_base(root)
    if not trash.is_dir():
        return []
    out = []
    for entry in sorted(trash.rglob("*")):
        if entry.is_dir():
            continue
        out.append({
            "trash_path": str(entry.relative_to(trash)),
            "size": entry.stat().st_size,
            "deleted": entry.stat().st_mtime,
        })
    return out


@mcp.tool
def restore(root: str, trash_path: str) -> dict:
    """Restore an item from the recycle bin to its original location.

    The reverse of `delete`. The item is moved back to the path it was
    deleted from. If something already occupies that original location, the
    restore is refused rather than overwriting it.

    Args:
        root:
            One of 'devops', 'services', 'infra'.
        trash_path:
            The item's path inside the bin, as reported by `list_trash`
            (relative to the bin).

    Returns:
        A dict with 'ok' and 'restored' (the original path, relative to the
        root).

    Raises:
        ValueError:
            If trash_path falls outside the bin, is not found, or the
            original location is already occupied.
    """
    trash = _trash_base(root)
    src = (trash / trash_path).resolve()
    if trash not in src.parents:
        raise ValueError(f"Path outside recycle bin: {trash_path!r}")
    if not src.exists():
        raise ValueError(f"Not found in recycle bin: {trash_path!r}")

    dest = ROOTS[root].resolve() / src.relative_to(trash)
    if dest.exists():
        raise ValueError(
            f"Original location already occupied: {dest.relative_to(ROOTS[root].resolve())!r}"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    return {"ok": True, "restored": str(dest.relative_to(ROOTS[root].resolve()))}


@mcp.tool
def empty_trash(root: str) -> dict:
    """Permanently remove everything in the root's recycle bin.

    This is irreversible and is meant to be confirmed with Lars before it
    is called.

    Args:
        root:
            One of 'devops', 'services', 'infra'.

    Returns:
        A dict with 'ok' and 'removed' (the number of files deleted).
    """
    trash = _trash_base(root)
    if not trash.is_dir():
        return {"ok": True, "removed": 0}
    count = sum(1 for p in trash.rglob("*") if p.is_file())
    shutil.rmtree(str(trash))
    return {"ok": True, "removed": count}


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=8765)
