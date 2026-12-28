"""Generic Forecast-in-Environment workspace + sandboxed Python tools for fri_forecaster.

Any caller (EEAI, AIRO, RSI, ForecastBench, ad-hoc scripts) can seed a workspace
directory with instructions, specs, data files, and a validator, then run a model
through `fri_forecaster.baseline` / `fri_forecaster.harness` with:
  - `--no-builtin-tools` preserved (host bash is NEVER exposed),
  - workspace-jailed file tools (`read`, `write`, `edit`, `ls`, `grep`) that block
    path traversal, escaping symlinks, and writes to read-only files,
  - a sandboxed Python runner (`run_python`) executed with a stripped environment
    (no API keys or host secrets), disabled networking (`bwrap --unshare-net` or
    `unshare -Urn`), workspace cwd/mount containment, and read-only overlays for
    protected workspace files.

All web research remains strictly on `web_search` and `read_page` so
`FORECASTER_BLOCK_URL_PATTERNS` and `evidence[]` logging remain intact.
"""
from __future__ import annotations

import functools
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Sequence

DEFAULT_READ_LIMIT = 200
MAX_READ_LIMIT = 2000
MAX_READ_BYTES = 64 * 1024
MAX_WRITE_BYTES = 10 * 1024 * 1024
DEFAULT_LS_LIMIT = 200
MAX_LS_LIMIT = 1000
DEFAULT_GREP_LIMIT = 100
MAX_GREP_LIMIT = 500
MAX_GREP_FILE_BYTES = 5 * 1024 * 1024
DEFAULT_PYTHON_TIMEOUT = 120.0
MAX_PYTHON_TIMEOUT = 600.0
MAX_PYTHON_OUTPUT_BYTES = 64 * 1024

WORKSPACE_TOOL_NAMES = frozenset({"read", "write", "edit", "ls", "grep", "run_python"})


# ── Path confinement ─────────────────────────────────────────────────────────

def _normalize_rel_posix(raw: str) -> str:
    """Normalize a workspace-relative path to clean POSIX form (never absolute, never escaping)."""
    if not isinstance(raw, str):
        raise ValueError("path must be a string")
    if "\x00" in raw:
        raise PermissionError("path contains NUL byte")
    s = raw.strip()
    if not s:
        raise ValueError("path must be non-empty")
    if "\\" in s:
        raise PermissionError("backslashes are not allowed in workspace paths")
    if s.startswith("/") or os.path.isabs(s):
        raise PermissionError(f"absolute paths are not allowed: {raw!r}")
    parts: list[str] = []
    for part in s.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise PermissionError(f"path escapes workspace: {raw!r}")
            parts.pop()
            continue
        parts.append(part)
    return "/".join(parts) if parts else "."


def _normalize_readonly(readonly: Sequence[str] | None) -> tuple[str, ...]:
    out: list[str] = []
    for item in readonly or ():
        norm = _normalize_rel_posix(str(item))
        if norm != "." and norm not in out:
            out.append(norm)
    return tuple(sorted(out, key=lambda p: (p.count("/"), p)))


def _is_readonly_rel(rel_posix: str, readonly: Sequence[str]) -> bool:
    for ro in readonly:
        if rel_posix == ro or rel_posix.startswith(ro + "/"):
            return True
    return False


def _within_root(root_real: str, candidate_real: str) -> bool:
    try:
        return os.path.commonpath([root_real, candidate_real]) == root_real
    except ValueError:
        return False


def resolve_workspace_path(
    workspace_dir: str | Path,
    rel_path: str,
    *,
    must_exist: bool = False,
    for_write: bool = False,
    allow_root: bool = False,
    readonly: Sequence[str] = (),
) -> tuple[str, str]:
    """Resolve `rel_path` strictly inside `workspace_dir`.

    Returns `(abs_path, rel_posix)`.
    Blocks:
      - absolute paths, NUL bytes, backslashes, `..` traversal outside workspace,
      - symlinks whose target escapes the workspace (including intermediate or dangling symlinks),
      - writing/editing through any symlink,
      - writing/editing any path in `readonly` (or under a read-only directory).
    """
    root_real = os.path.realpath(os.fspath(workspace_dir))
    if not os.path.isdir(root_real):
        raise FileNotFoundError(f"workspace directory does not exist: {workspace_dir}")

    rel_posix = _normalize_rel_posix(rel_path)
    if rel_posix == ".":
        if for_write or not allow_root:
            raise PermissionError("operation requires a path inside the workspace, not workspace root")
        return root_real, "."

    ro_norm = _normalize_readonly(readonly)
    if for_write and _is_readonly_rel(rel_posix, ro_norm):
        raise PermissionError(f"path is read-only: {rel_posix}")

    # Walk components from root_real to catch symlinks (existing, intermediate, or dangling).
    cur = root_real
    parts = rel_posix.split("/")
    for idx, part in enumerate(parts):
        cur = os.path.join(cur, part)
        is_last = idx == len(parts) - 1
        if os.path.islink(cur):
            target_real = os.path.realpath(cur)
            if not _within_root(root_real, target_real):
                raise PermissionError(f"symlink escapes workspace: {rel_posix}")
            if for_write:
                raise PermissionError(f"writing through symlink is not allowed: {rel_posix}")
            # Also block reading/traversing into readonly checks using real target later.
        elif os.path.exists(cur):
            cur_real = os.path.realpath(cur)
            if not _within_root(root_real, cur_real):
                raise PermissionError(f"path escapes workspace: {rel_posix}")
        elif not is_last and must_exist:
            raise FileNotFoundError(f"path does not exist: {rel_posix}")

    final_real = os.path.realpath(cur)
    if not _within_root(root_real, final_real):
        raise PermissionError(f"path escapes workspace: {rel_posix}")

    # Check read-only against the resolved relative path too (prevents aliasing via internal symlink).
    if for_write:
        real_rel = os.path.relpath(final_real, root_real).replace(os.sep, "/")
        if _is_readonly_rel(real_rel, ro_norm):
            raise PermissionError(f"path is read-only: {rel_posix}")

    if must_exist and not os.path.exists(cur):
        raise FileNotFoundError(f"path does not exist: {rel_posix}")

    return final_real, rel_posix


# ── Workspace preparation ────────────────────────────────────────────────────

def _chmod_writable(path: str) -> None:
    if not os.path.exists(path) or os.path.islink(path):
        return
    try:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        if os.path.isdir(path):
            os.chmod(path, mode | stat.S_IWUSR | stat.S_IXUSR)
        else:
            os.chmod(path, mode | stat.S_IWUSR)
    except OSError:
        pass


def _chmod_readonly(path: str) -> None:
    if not os.path.exists(path) or os.path.islink(path):
        return
    try:
        if os.path.isdir(path):
            for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
                for fn in filenames:
                    fp = os.path.join(dirpath, fn)
                    if not os.path.islink(fp):
                        mode = stat.S_IMODE(os.lstat(fp).st_mode)
                        os.chmod(fp, mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        else:
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            os.chmod(path, mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    except OSError:
        pass


def prepare_workspace(
    workspace_dir: str | Path,
    *,
    files: Mapping[str, str | bytes | Path] | None = None,
    readonly: Sequence[str] = (),
    ensure_dirs: Sequence[str] = (),
    preserve_existing: bool = False,
) -> str:
    """Create and seed a workspace directory, applying read-only permissions to protected paths.

    - `files`: mapping of workspace-relative path -> text (`str`), bytes (`bytes`), or source `Path`.
    - `readonly`: workspace-relative files or directories protected from writes/edits and overlaid
      read-only in the `bwrap` Python sandbox.
    - `ensure_dirs`: workspace-relative directories to create (e.g. `["output"]`).
    - `preserve_existing`: when True, existing non-readonly files are kept (for crash resume);
      readonly files are always verified/re-seeded to canonical contents.
    Returns the canonical absolute path (`os.path.realpath`) of `workspace_dir`.
    """
    os.makedirs(workspace_dir, exist_ok=True)
    root_real = os.path.realpath(os.fspath(workspace_dir))
    ro_norm = _normalize_readonly(readonly)

    for rel_dir in ensure_dirs or ():
        norm = _normalize_rel_posix(str(rel_dir))
        if norm == ".":
            continue
        target = os.path.join(root_real, *norm.split("/"))
        if not _within_root(root_real, os.path.realpath(os.path.dirname(target))):
            raise PermissionError(f"ensure_dirs path escapes workspace: {rel_dir!r}")
        os.makedirs(target, exist_ok=True)

    for rel_path, content in (files or {}).items():
        norm = _normalize_rel_posix(str(rel_path))
        if norm == ".":
            raise ValueError("file path cannot be '.'")
        target = os.path.join(root_real, *norm.split("/"))
        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        if not _within_root(root_real, os.path.realpath(parent)):
            raise PermissionError(f"file path escapes workspace: {rel_path!r}")
        if os.path.islink(target):
            raise PermissionError(f"refusing to seed through symlink: {rel_path!r}")
        is_ro = _is_readonly_rel(norm, ro_norm)
        if preserve_existing and not is_ro and os.path.exists(target):
            continue
        if os.path.exists(target):
            _chmod_writable(target)
        if isinstance(content, Path):
            data = content.read_bytes()
        elif isinstance(content, bytes):
            data = content
        elif isinstance(content, str):
            data = content.encode("utf-8")
        else:
            raise TypeError(f"file {rel_path!r}: expected str, bytes, or Path, got {type(content).__name__}")
        with open(target, "wb") as f:
            f.write(data)

    for ro in ro_norm:
        ro_abs = os.path.join(root_real, *ro.split("/"))
        if os.path.exists(ro_abs):
            _chmod_readonly(ro_abs)

    return root_real


# ── Workspace-jailed file tools ──────────────────────────────────────────────

def tool_read(params: dict[str, Any], *, workspace_dir: str, readonly: Sequence[str] = ()) -> dict[str, Any]:
    """Read a UTF-8 text file inside the workspace with 1-based line offset & limit."""
    path = params.get("path")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path is required")
    offset = params.get("offset", 1)
    limit = params.get("limit", DEFAULT_READ_LIMIT)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 1:
        raise ValueError("offset must be an integer >= 1")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer >= 1")
    limit = min(limit, MAX_READ_LIMIT)

    abs_path, rel = resolve_workspace_path(workspace_dir, path, must_exist=True)
    if not os.path.isfile(abs_path):
        raise IsADirectoryError(f"not a regular file: {rel}")

    with open(abs_path, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:8192]:
        raise ValueError(f"file appears to be binary: {rel}")

    text = raw.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        return {
            "path": rel,
            "start_line": 1,
            "end_line": 0,
            "total_lines": 0,
            "truncated": False,
            "content": "",
        }

    start_idx = offset - 1
    if start_idx >= total_lines:
        return {
            "path": rel,
            "start_line": offset,
            "end_line": total_lines,
            "total_lines": total_lines,
            "truncated": False,
            "content": "",
        }

    selected = all_lines[start_idx : start_idx + limit]
    out_lines: list[str] = []
    used_bytes = 0
    truncated_by_bytes = False
    for i, line in enumerate(selected, start=offset):
        formatted = f"{i}: {line}"
        line_bytes = len(formatted.encode("utf-8")) + 1
        if out_lines and used_bytes + line_bytes > MAX_READ_BYTES:
            truncated_by_bytes = True
            break
        out_lines.append(formatted)
        used_bytes += line_bytes

    end_line = offset + len(out_lines) - 1
    truncated = truncated_by_bytes or (end_line < total_lines)
    return {
        "path": rel,
        "start_line": offset,
        "end_line": end_line,
        "total_lines": total_lines,
        "truncated": truncated,
        "content": "\n".join(out_lines),
    }


def _atomic_write_bytes(abs_path: str, data: bytes) -> None:
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-ws-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def tool_write(params: dict[str, Any], *, workspace_dir: str, readonly: Sequence[str] = ()) -> dict[str, Any]:
    """Create or overwrite a UTF-8 text file inside the workspace (blocking read-only & escapes)."""
    path = params.get("path")
    content = params.get("content")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path is required")
    if not isinstance(content, str):
        raise ValueError("content must be a string")

    data = content.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError(f"content exceeds max write size ({len(data)} > {MAX_WRITE_BYTES} bytes)")

    abs_path, rel = resolve_workspace_path(workspace_dir, path, for_write=True, readonly=readonly)
    if os.path.isdir(abs_path):
        raise IsADirectoryError(f"cannot overwrite directory: {rel}")

    _atomic_write_bytes(abs_path, data)
    return {
        "ok": True,
        "path": rel,
        "bytes": len(data),
        "lines": len(content.splitlines()),
    }


def tool_edit(params: dict[str, Any], *, workspace_dir: str, readonly: Sequence[str] = ()) -> dict[str, Any]:
    """Exact string replacement in an existing UTF-8 file inside the workspace."""
    path = params.get("path")
    old_text = params.get("old_text")
    new_text = params.get("new_text")
    replace_all = bool(params.get("replace_all", False))
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path is required")
    if not isinstance(old_text, str) or not old_text:
        raise ValueError("old_text must be a non-empty string")
    if not isinstance(new_text, str):
        raise ValueError("new_text must be a string")

    abs_path, rel = resolve_workspace_path(workspace_dir, path, must_exist=True, for_write=True, readonly=readonly)
    if not os.path.isfile(abs_path):
        raise IsADirectoryError(f"not a regular file: {rel}")

    with open(abs_path, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:8192]:
        raise ValueError(f"file appears to be binary: {rel}")
    text = raw.decode("utf-8")

    count = text.count(old_text)
    if count == 0:
        raise ValueError(f"old_text not found in {rel}")
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_text matched {count} times in {rel}; provide more surrounding context or set replace_all=true"
        )

    updated = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
    data = updated.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError(f"edited content exceeds max write size ({len(data)} > {MAX_WRITE_BYTES} bytes)")

    _atomic_write_bytes(abs_path, data)
    return {
        "ok": True,
        "path": rel,
        "replacements": count if replace_all else 1,
        "bytes": len(data),
    }


def tool_ls(params: dict[str, Any], *, workspace_dir: str, readonly: Sequence[str] = ()) -> dict[str, Any]:
    """List files and directories inside the workspace without traversing escaping symlinks."""
    rel_in = params.get("path", ".")
    if rel_in is None or rel_in == "":
        rel_in = "."
    recursive = bool(params.get("recursive", False))
    max_entries = params.get("max_entries", DEFAULT_LS_LIMIT)
    if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
        raise ValueError("max_entries must be an integer >= 1")
    max_entries = min(max_entries, MAX_LS_LIMIT)

    root_real = os.path.realpath(workspace_dir)
    abs_path, rel = resolve_workspace_path(workspace_dir, str(rel_in), must_exist=True, allow_root=True)
    ro_norm = _normalize_readonly(readonly)

    if os.path.isfile(abs_path):
        st = os.lstat(abs_path)
        return {
            "path": rel,
            "entries": [{
                "path": rel,
                "type": "file",
                "bytes": st.st_size,
                "readonly": _is_readonly_rel(rel, ro_norm),
            }],
            "truncated": False,
        }

    entries: list[dict[str, Any]] = []
    truncated = False

    def _entry_info(full: str, entry_rel: str) -> dict[str, Any] | None:
        if os.path.islink(full):
            target = os.path.realpath(full)
            if not _within_root(root_real, target):
                return None  # Never expose targets outside workspace
            return {
                "path": entry_rel,
                "type": "symlink",
                "readonly": _is_readonly_rel(entry_rel, ro_norm),
            }
        st = os.lstat(full)
        is_dir = stat.S_ISDIR(st.st_mode)
        return {
            "path": entry_rel + ("/" if is_dir else ""),
            "type": "dir" if is_dir else "file",
            **({} if is_dir else {"bytes": st.st_size}),
            "readonly": _is_readonly_rel(entry_rel, ro_norm),
        }

    if not recursive:
        names = sorted(os.listdir(abs_path))
        for name in names:
            if name.startswith(".tmp-ws-"):
                continue
            full = os.path.join(abs_path, name)
            entry_rel = name if rel == "." else f"{rel}/{name}"
            info = _entry_info(full, entry_rel)
            if info is None:
                continue
            if len(entries) >= max_entries:
                truncated = True
                break
            entries.append(info)
    else:
        for dirpath, dirnames, filenames in os.walk(abs_path, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".tmp-ws-"))
            filenames = sorted(f for f in filenames if not f.startswith(".tmp-ws-"))
            for name in dirnames + filenames:
                full = os.path.join(dirpath, name)
                entry_rel = os.path.relpath(full, root_real).replace(os.sep, "/")
                info = _entry_info(full, entry_rel)
                if info is None:
                    continue
                if len(entries) >= max_entries:
                    truncated = True
                    break
                entries.append(info)
            if truncated:
                break

    return {"path": rel, "entries": entries, "truncated": truncated}


def tool_grep(params: dict[str, Any], *, workspace_dir: str, readonly: Sequence[str] = ()) -> dict[str, Any]:
    """Search text files inside the workspace with a regex or fixed string."""
    pattern = params.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern must be a non-empty string")
    rel_in = params.get("path", ".")
    if rel_in is None or rel_in == "":
        rel_in = "."
    fixed_strings = bool(params.get("fixed_strings", False))
    case_insensitive = bool(params.get("case_insensitive", False))
    max_matches = params.get("max_matches", DEFAULT_GREP_LIMIT)
    if isinstance(max_matches, bool) or not isinstance(max_matches, int) or max_matches < 1:
        raise ValueError("max_matches must be an integer >= 1")
    max_matches = min(max_matches, MAX_GREP_LIMIT)

    flags = re.IGNORECASE if case_insensitive else 0
    try:
        rx = re.compile(re.escape(pattern) if fixed_strings else pattern, flags)
    except re.error as exc:
        raise ValueError(f"invalid regex pattern: {exc}") from exc

    root_real = os.path.realpath(workspace_dir)
    abs_path, rel = resolve_workspace_path(workspace_dir, str(rel_in), must_exist=True, allow_root=True)

    candidates: list[str] = []
    if os.path.isfile(abs_path):
        candidates.append(abs_path)
    else:
        for dirpath, dirnames, filenames in os.walk(abs_path, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".tmp-ws-"))
            for fn in sorted(filenames):
                if fn.startswith(".tmp-ws-"):
                    continue
                full = os.path.join(dirpath, fn)
                if os.path.islink(full):
                    continue
                if _within_root(root_real, os.path.realpath(full)):
                    candidates.append(full)

    matches: list[dict[str, Any]] = []
    truncated = False
    files_searched = 0

    for full in candidates:
        try:
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_GREP_FILE_BYTES:
                continue
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        files_searched += 1
        rel_file = os.path.relpath(full, root_real).replace(os.sep, "/")
        for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
            if rx.search(line):
                matches.append({
                    "path": rel_file,
                    "line": lineno,
                    "text": line[:500],
                })
                if len(matches) >= max_matches:
                    truncated = True
                    break
        if truncated:
            break

    return {
        "path": rel,
        "pattern": pattern,
        "matches": matches,
        "truncated": truncated,
        "files_searched": files_searched,
    }


# ── Sandboxed Python runner ──────────────────────────────────────────────────

def _minimal_sandbox_env(python_executable: str, *, home_dir: str, tmp_dir: str) -> dict[str, str]:
    """Strictly stripped environment for sandboxed Python: zero API keys, zero host secrets."""
    py_bin = os.path.dirname(os.path.abspath(python_executable))
    path_parts = ["/usr/bin", "/bin"]
    if py_bin not in path_parts:
        path_parts.insert(0, py_bin)
    return {
        "PATH": ":".join(path_parts),
        "HOME": home_dir,
        "TMPDIR": tmp_dir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "OPENBLAS_NUM_THREADS": "2",
        "OMP_NUM_THREADS": "2",
    }


def _extra_python_ro_binds(python_executable: str) -> list[str]:
    """Return any extra read-only directory prefixes needed for `python_executable`
    (e.g. a virtualenv or uv-managed CPython outside /usr) without exposing /home or secrets."""
    std_roots = ("/usr", "/lib", "/lib64", "/bin", "/sbin")
    candidates: list[str] = []

    py_abs = os.path.abspath(python_executable)
    py_real = os.path.realpath(python_executable)
    for p in (py_abs, py_real):
        # Typically <prefix>/bin/python3 -> <prefix>
        bindir = os.path.dirname(p)
        prefix = os.path.dirname(bindir) if os.path.basename(bindir) == "bin" else bindir
        if prefix and os.path.isdir(prefix):
            candidates.append(prefix)

    # Also inspect sys.prefix / sys.base_prefix when running under the same interpreter.
    if os.path.realpath(sys.executable) == py_real or os.path.abspath(sys.executable) == py_abs:
        for p in (sys.prefix, sys.base_prefix):
            if p and os.path.isdir(p):
                candidates.append(os.path.abspath(p))
                candidates.append(os.path.realpath(p))

    out: list[str] = []
    for cand in candidates:
        cand = os.path.normpath(cand)
        if cand == "/" or any(cand == r or cand.startswith(r + "/") for r in std_roots):
            continue
        # Never bind broad top-level home/etc/srv roots — require a concrete runtime dir (>= 2 segments).
        if cand.count("/") < 2:
            continue
        if cand not in out:
            out.append(cand)
    return sorted(out, key=lambda p: (p.count("/"), p))


@functools.lru_cache(maxsize=4)
def detect_sandbox_backend(preferred: str | None = None) -> str | None:
    """Detect and verify a working unprivileged network-isolated sandbox backend.

    Prefers `bwrap` (mount + network + pid + ipc + uts namespace isolation); falls back
    to `unshare` (`unshare -Urn`) if `bwrap` is unavailable. Returns None if neither works
    (fail-closed).
    """
    order = [preferred] if preferred in ("bwrap", "unshare") else ["bwrap", "unshare"]
    for backend in order:
        if backend == "bwrap":
            bwrap = shutil.which("bwrap")
            if not bwrap:
                continue
            try:
                proc = subprocess.run(
                    [
                        bwrap, "--clearenv", "--unshare-net", "--unshare-pid",
                        "--unshare-ipc", "--unshare-uts", "--die-with-parent",
                        "--new-session",
                        "--ro-bind", "/usr", "/usr",
                        "--ro-bind-try", "/lib", "/lib",
                        "--ro-bind-try", "/lib64", "/lib64",
                        "--ro-bind-try", "/bin", "/bin",
                        "--proc", "/proc",
                        "--dev", "/dev",
                        "--tmpfs", "/tmp",
                        "--", "/bin/true",
                    ],
                    capture_output=True,
                    timeout=10,
                )
                if proc.returncode == 0:
                    return "bwrap"
            except Exception:
                continue
        elif backend == "unshare":
            unshare = shutil.which("unshare")
            if not unshare:
                continue
            try:
                proc = subprocess.run(
                    [unshare, "-Urn", "/bin/true"],
                    capture_output=True,
                    timeout=10,
                )
                if proc.returncode == 0:
                    return "unshare"
            except Exception:
                continue
    return None


def _truncate_output(raw: bytes, max_bytes: int = MAX_PYTHON_OUTPUT_BYTES) -> tuple[str, bool]:
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="replace"), False
    head = raw[:max_bytes].decode("utf-8", errors="replace")
    return f"{head}\n... [truncated; {len(raw)} bytes total]", True


def run_sandboxed_python(
    workspace_dir: str | Path,
    *,
    code: str | None = None,
    script: str | None = None,
    args: Sequence[str] = (),
    readonly: Sequence[str] = (),
    timeout_seconds: float = DEFAULT_PYTHON_TIMEOUT,
    python_executable: str | None = None,
    sandbox_backend: str | None = None,
) -> dict[str, Any]:
    """Execute Python inside a networkless, env-stripped, workspace-contained sandbox.

    Exactly one of `code` (inline Python source, passed via stdin) or `script`
    (workspace-relative `.py` path) must be supplied.
    """
    has_code = isinstance(code, str) and bool(code.strip())
    has_script = isinstance(script, str) and bool(script.strip())
    if has_code == has_script:
        raise ValueError("specify exactly one of 'code' or 'script'")

    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a positive number")
    timeout = min(float(timeout_seconds), MAX_PYTHON_TIMEOUT)

    arg_list: list[str] = []
    for a in args or ():
        if not isinstance(a, str):
            raise ValueError("all entries in args must be strings")
        if "\x00" in a:
            raise PermissionError("NUL byte in args is not allowed")
        arg_list.append(a)

    root_real = os.path.realpath(os.fspath(workspace_dir))
    if not os.path.isdir(root_real):
        raise FileNotFoundError(f"workspace directory does not exist: {workspace_dir}")

    script_rel: str | None = None
    if has_script:
        abs_script, script_rel = resolve_workspace_path(root_real, script, must_exist=True)
        if not os.path.isfile(abs_script):
            raise ValueError(f"script is not a regular file: {script_rel}")

    backend = detect_sandbox_backend(sandbox_backend)
    if backend is None:
        raise RuntimeError(
            "sandboxed Python requires unprivileged 'bwrap' or 'unshare -Urn' network isolation; "
            "refusing to run unsandboxed"
        )

    py_exe = python_executable or sys.executable
    ro_norm = _normalize_readonly(readonly)
    stdin_bytes = code.encode("utf-8") if has_code else b""

    if backend == "bwrap":
        bwrap = shutil.which("bwrap")
        assert bwrap is not None
        env = _minimal_sandbox_env(py_exe, home_dir="/workspace", tmp_dir="/tmp")
        cmd: list[str] = [
            bwrap,
            "--clearenv",
            "--unshare-net",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--die-with-parent",
            "--new-session",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind-try", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind-try", "/bin", "/bin",
            "--ro-bind-try", "/sbin", "/sbin",
            "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
            "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--ro-bind-try", "/etc/ld.so.conf", "/etc/ld.so.conf",
            "--ro-bind-try", "/etc/ld.so.conf.d", "/etc/ld.so.conf.d",
            "--ro-bind-try", "/etc/localtime", "/etc/localtime",
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--bind", root_real, "/workspace",
        ]
        for extra_prefix in _extra_python_ro_binds(py_exe):
            cmd.extend(["--ro-bind", extra_prefix, extra_prefix])
        for ro in ro_norm:
            ro_abs = os.path.join(root_real, *ro.split("/"))
            if os.path.exists(ro_abs) and not os.path.islink(ro_abs):
                cmd.extend(["--ro-bind", ro_abs, f"/workspace/{ro}"])
        cmd.extend(["--chdir", "/workspace"])
        for k, v in env.items():
            cmd.extend(["--setenv", k, v])
        cmd.append("--")
        cmd.extend([py_exe, "-s"])
        if has_script:
            cmd.extend([script_rel, *arg_list])
        else:
            cmd.extend(["-", *arg_list])
        popen_env = {"PATH": "/usr/bin:/bin"}
        popen_cwd = root_real
    else:
        # Secondary fallback: unshare -Urn with stripped env and workspace cwd.
        unshare = shutil.which("unshare")
        assert unshare is not None
        tmp_dir = tempfile.mkdtemp(prefix="fri-ws-tmp-")
        env = _minimal_sandbox_env(py_exe, home_dir=root_real, tmp_dir=tmp_dir)
        cmd = [unshare, "-Urn", py_exe, "-s"]
        if has_script:
            cmd.extend([script_rel, *arg_list])
        else:
            cmd.extend(["-", *arg_list])
        popen_env = env
        popen_cwd = root_real

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=popen_env,
        cwd=popen_cwd,
        start_new_session=True,
    )
    timed_out = False
    try:
        out_bytes, err_bytes = proc.communicate(input=stdin_bytes, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out_bytes, err_bytes = proc.communicate()
    finally:
        if backend == "unshare":
            shutil.rmtree(env["TMPDIR"], ignore_errors=True)

    stdout_text, stdout_trunc = _truncate_output(out_bytes or b"")
    stderr_text, stderr_trunc = _truncate_output(err_bytes or b"")
    return {
        "ok": (not timed_out) and proc.returncode == 0,
        "returncode": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "sandbox": backend,
        "stdout": stdout_text,
        "stderr": stderr_text,
        **({"stdout_truncated": True} if stdout_trunc else {}),
        **({"stderr_truncated": True} if stderr_trunc else {}),
    }


def tool_run_python(
    params: dict[str, Any],
    *,
    workspace_dir: str,
    readonly: Sequence[str] = (),
    python_executable: str | None = None,
    default_timeout: float = DEFAULT_PYTHON_TIMEOUT,
    sandbox_backend: str | None = None,
) -> dict[str, Any]:
    """Declarative extra_tool handler for `run_python`."""
    code = params.get("code")
    script = params.get("script")
    args = params.get("args") or []
    if not isinstance(args, list):
        raise ValueError("args must be an array of strings")
    timeout = params.get("timeout_seconds", default_timeout)
    if timeout is None:
        timeout = default_timeout
    return run_sandboxed_python(
        workspace_dir,
        code=code,
        script=script,
        args=args,
        readonly=readonly,
        timeout_seconds=float(timeout),
        python_executable=python_executable,
        sandbox_backend=sandbox_backend,
    )


# ── Declarative extra_tools builder & high-level runner ──────────────────────

def workspace_tools(
    workspace_dir: str | Path,
    *,
    readonly: Sequence[str] = (),
    allow_python: bool = True,
    python_executable: str | None = None,
    python_timeout: float = DEFAULT_PYTHON_TIMEOUT,
    sandbox_backend: str | None = None,
) -> list[dict[str, Any]]:
    """Build declarative `extra_tools` specs for workspace-jailed file tools + sandboxed Python."""
    ws_real = os.path.realpath(os.fspath(workspace_dir))
    ro_list = list(_normalize_readonly(readonly))
    common_kw: dict[str, Any] = {"workspace_dir": ws_real, "readonly": ro_list}

    tools: list[dict[str, Any]] = [
        {
            "name": "read",
            "description": (
                "Read a UTF-8 text file inside the workspace. Paths are relative to the workspace root. "
                "Supports 1-based line `offset` and `limit` (default 200, max 2000)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative file path"},
                    "offset": {"type": "integer", "minimum": 1, "description": "1-based starting line number"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_READ_LIMIT, "description": "Max lines to read"},
                },
                "required": ["path"],
            },
            "handler": {"module": "fri_forecaster.workspace", "function": "tool_read", "kwargs": common_kw},
            "timeout_seconds": 30.0,
        },
        {
            "name": "write",
            "description": (
                "Create or overwrite a UTF-8 text file inside the workspace (creates parent directories "
                "automatically). Cannot modify read-only workspace files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative file path"},
                    "content": {"type": "string", "description": "Full file contents to write"},
                },
                "required": ["path", "content"],
            },
            "handler": {"module": "fri_forecaster.workspace", "function": "tool_write", "kwargs": common_kw},
            "timeout_seconds": 30.0,
        },
        {
            "name": "edit",
            "description": (
                "Replace exact text in an existing UTF-8 file inside the workspace. Fails if `old_text` "
                "is missing or matches multiple times unless `replace_all` is true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative file path"},
                    "old_text": {"type": "string", "description": "Exact existing text to replace"},
                    "new_text": {"type": "string", "description": "Replacement text"},
                    "replace_all": {"type": "boolean", "description": "Replace all occurrences (default false)"},
                },
                "required": ["path", "old_text", "new_text"],
            },
            "handler": {"module": "fri_forecaster.workspace", "function": "tool_edit", "kwargs": common_kw},
            "timeout_seconds": 30.0,
        },
        {
            "name": "ls",
            "description": "List files and directories inside the workspace (relative path, default '.').",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Workspace-relative directory path (default '.')"},
                    "recursive": {"type": "boolean", "description": "List recursively (default false)"},
                    "max_entries": {"type": "integer", "minimum": 1, "maximum": MAX_LS_LIMIT},
                },
            },
            "handler": {"module": "fri_forecaster.workspace", "function": "tool_ls", "kwargs": common_kw},
            "timeout_seconds": 30.0,
        },
        {
            "name": "grep",
            "description": "Search text files inside the workspace for a regex or literal string.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex pattern (or literal with fixed_strings=true)"},
                    "path": {"type": "string", "description": "Workspace-relative file or directory (default '.')"},
                    "fixed_strings": {"type": "boolean", "description": "Treat pattern as literal string"},
                    "case_insensitive": {"type": "boolean", "description": "Case-insensitive search"},
                    "max_matches": {"type": "integer", "minimum": 1, "maximum": MAX_GREP_LIMIT},
                },
                "required": ["pattern"],
            },
            "handler": {"module": "fri_forecaster.workspace", "function": "tool_grep", "kwargs": common_kw},
            "timeout_seconds": 30.0,
        },
    ]

    if allow_python:
        py_kw: dict[str, Any] = {
            **common_kw,
            "default_timeout": float(python_timeout),
            **({"python_executable": python_executable} if python_executable else {}),
            **({"sandbox_backend": sandbox_backend} if sandbox_backend else {}),
        }
        tools.append({
            "name": "run_python",
            "description": (
                "Run Python inside a networkless, workspace-confined sandbox with a stripped environment. "
                "Provide either `script` (a workspace-relative .py file, e.g. 'validate.py' or 'model.py') "
                "or inline `code`, plus optional CLI `args`. Read-only workspace files cannot be modified. "
                "Use `web_search` and `read_page` for any web research."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "script": {"type": "string", "description": "Workspace-relative path to a Python script to execute"},
                    "code": {"type": "string", "description": "Inline Python source code to execute"},
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional CLI arguments passed to the script",
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "minimum": 1,
                        "maximum": MAX_PYTHON_TIMEOUT,
                        "description": f"Timeout in seconds (default {int(python_timeout)}, max {int(MAX_PYTHON_TIMEOUT)})",
                    },
                },
            },
            "handler": {"module": "fri_forecaster.workspace", "function": "tool_run_python", "kwargs": py_kw},
            "timeout_seconds": float(min(python_timeout + 15.0, MAX_PYTHON_TIMEOUT + 15.0)),
        })

    return tools


def run(
    model: str,
    prompt: str,
    *,
    workdir: str | Path,
    workspace_dir: str | Path | None = None,
    files: Mapping[str, str | bytes | Path] | None = None,
    readonly: Sequence[str] = (),
    ensure_dirs: Sequence[str] = (),
    preserve_existing: bool = False,
    prior_history: Mapping[str, Any] | None = None,
    history_model: str | Mapping[str, Any] | None = None,
    submit_forecast: dict[str, Any] | None = None,
    submit_validator: dict[str, Any] | None = None,
    allow_python: bool = True,
    python_executable: str | None = None,
    python_timeout: float = DEFAULT_PYTHON_TIMEOUT,
    sandbox_backend: str | None = None,
    extra_tools: Sequence[dict[str, Any]] | None = None,
    max_turns: int | None = None,
    timeout: float | None = None,
    thinking: str | None = None,
    env: Mapping[str, str] | None = None,
    retries: int = 0,
    pi: str | None = None,
    harness_run=None,
) -> dict[str, Any]:
    """Run one Forecast-in-Environment call through `fri_forecaster.baseline`.

    - Seeds `workspace_dir` (default: `<workdir>/workspace`, persistent across retries).
    - Optional `prior_history` config (`{scope: 'none'|'ensemble'|'self', rounds: [...], ...}`)
      materializes scoped prior forecasts and full rationales into a read-only workspace
      subdirectory (never editable by tools or sandboxed Python) and appends a concise
      in-environment pointer to the prompt when `append_prompt` is enabled.
    - Exposes `web_search`, `read_page`, workspace-jailed `read`/`write`/`edit`/`ls`/`grep`,
      sandboxed `run_python`, and `submit_forecast` (NO `submit_cells`, NO `flat_context`).
    - Leaves the transcript strictly append-only so native `pi 1.7.x` auto-compaction works
      cleanly without Anthropic `drop_block` signature mismatches.
    - Optional `submit_validator` (`{file|module, function, kwargs}`) gates `submit_forecast`
      before `max_turns` forcing so validation errors are returned to the model to fix.
    """
    from . import baseline, prior_history as prior_history_mod

    merged_files: dict[str, str | bytes | Path] = dict(files or {})
    merged_readonly: list[str] = list(readonly)
    effective_prompt = prompt
    history_bundle = None

    if prior_history is not None:
        target = history_model if history_model is not None else model
        history_bundle = prior_history_mod.materialize_config(prior_history, target_model=target)
        if history_bundle.history_dir is not None:
            prior_history_mod.check_no_path_collisions(merged_files, history_bundle.history_dir)
            merged_files.update(history_bundle.files)
            for ro_item in history_bundle.readonly:
                if ro_item not in merged_readonly:
                    merged_readonly.append(ro_item)
            effective_prompt = prior_history_mod.apply_prompt_instruction(prompt, history_bundle)

    ws_path = prepare_workspace(
        workspace_dir or os.path.join(os.fspath(workdir), "workspace"),
        files=merged_files,
        readonly=merged_readonly,
        ensure_dirs=ensure_dirs,
        preserve_existing=preserve_existing,
    )
    ws_tools = workspace_tools(
        ws_path,
        readonly=merged_readonly,
        allow_python=allow_python,
        python_executable=python_executable,
        python_timeout=python_timeout,
        sandbox_backend=sandbox_backend,
    )
    if extra_tools:
        ws_tools = ws_tools + list(extra_tools)

    final_tool = submit_forecast or {
        "description": (
            "Call ONCE when all workspace output files are written and pass validation. "
            "Provide a concise overall rationale and the key sources you consulted."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "rationale": {"type": "string", "description": "Short summary of your modeling approach and key drivers"},
                "key_sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Key sources or URLs consulted",
                },
            },
            "required": ["rationale"],
        },
    }

    res = baseline.run(
        model,
        effective_prompt,
        workdir=os.fspath(workdir),
        cell_schema={"type": "object"},
        key_fields=["id"],
        allowed_keys=[],
        submit_forecast=final_tool,
        submit_cells=None,
        env=dict(env) if env is not None else None,
        timeout=timeout,
        retries=retries,
        pi=pi,
        harness_run=harness_run,
        max_turns=max_turns,
        thinking=thinking,
        flat_context=None,
        extra_tools=ws_tools,
        submit_validator=submit_validator,
    )
    res["workspace_dir"] = ws_path
    if history_bundle is not None:
        res["prior_history"] = history_bundle.metadata
    return res


def validate_workspace_script(
    answer: dict[str, Any],
    *,
    workspace_dir: str,
    script: str,
    args: Sequence[str] = (),
    readonly: Sequence[str] = (),
    timeout_seconds: float = DEFAULT_PYTHON_TIMEOUT,
    python_executable: str | None = None,
    sandbox_backend: str | None = None,
) -> list[str]:
    """Generic sandboxed submission validator for `submit_forecast` gating.

    Executes a workspace-relative validation script (e.g. `validate.py`) inside the
    networkless, env-stripped Python sandbox (never with host API keys or network).
    Returns `[]` on exit code 0, or a list of problem strings on failure (parsing
    `{"problems": [...]}` JSON from stdout when present).
    """
    res = run_sandboxed_python(
        workspace_dir,
        script=script,
        args=args,
        readonly=readonly,
        timeout_seconds=timeout_seconds,
        python_executable=python_executable,
        sandbox_backend=sandbox_backend,
    )
    if res.get("ok"):
        return []
    if res.get("timed_out"):
        return [f"validation script {script!r} timed out after {timeout_seconds:g}s"]

    stdout = (res.get("stdout") or "").strip()
    stderr = (res.get("stderr") or "").strip()
    if stdout:
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict) and isinstance(parsed.get("problems"), list) and parsed["problems"]:
                return [str(p) for p in parsed["problems"]]
        except ValueError:
            pass
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if lines:
            return lines[:50]
    if stderr:
        lines = [line.strip() for line in stderr.splitlines() if line.strip()]
        if lines:
            return lines[:20]
    return [f"validation script {script!r} exited with code {res.get('returncode')}"]

