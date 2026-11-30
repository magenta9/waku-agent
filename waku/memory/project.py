"""The Git repository to which a personal ACP thread belongs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit


class ProjectIdentityError(ValueError):
    """The repository cannot be identified safely for this conversation."""


def git_environment() -> dict[str, str]:
    """Let the thread directory select the checkout, index and namespace."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _git(folder: Path, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(folder), *args], capture_output=True,
                                text=True, check=False, timeout=3, env=git_environment())
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _local_key(directory: Path) -> str:
    info = directory.stat()
    birth = getattr(info, "st_birthtime", None)
    if birth is None and sys.platform.startswith("linux"):
        # GNU stat uses statx for the creation time older Python versions omit.
        try:
            result = subprocess.run(["stat", "--format=%w", "--", directory], capture_output=True, text=True,
                                    check=False, timeout=3, env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
        except (OSError, subprocess.TimeoutExpired):
            result = None
        birth = result.stdout.strip() if result and result.returncode == 0 else None
    if birth in (None, "", "-"):
        raise ProjectIdentityError("Set a Git origin to use project memory on this filesystem.")
    identity = f"git-directory/{info.st_dev}/{info.st_ino}/{birth}"
    return "repo-" + hashlib.sha256(identity.encode()).hexdigest()


def _remote_target(raw: str) -> Path | str | None:
    """Return a local Git path or the normalized name of a remote repository."""
    scp_path = None
    if "://" not in raw:
        scp = re.fullmatch(r"((?:[^/@:]+@)?[^/:]+):(.+)", raw)
        if not scp:
            return Path(raw)
        scp_path = scp[2]
        raw = f"ssh://{scp[1]}"
    try:
        url = urlsplit(raw)
        host = (url.hostname or "").lower()
        port = url.port
    except ValueError:
        return None
    if url.scheme == "file" and host in ("", "localhost"):
        return Path(unquote(url.path))
    path = scp_path if scp_path is not None else url.path
    if not host or not path.strip("/"):
        return None
    default_port = {"ssh": 22, "https": 443, "http": 80, "git": 9418}.get(url.scheme)
    normalized_port = None if port == default_port else port
    if (host in {"github.com", "gitlab.com", "bitbucket.org"} and normalized_port is None
            and url.scheme in {"http", "https", "ssh", "git"}
            and (url.scheme != "ssh" or url.username in (None, "git"))):
        path = path.strip("/").removesuffix(".git")
        key = host + "/" + (path.lower() if host == "github.com" else path)
    else:
        # Self-hosted SSH accounts can have distinct homes and repository namespaces.
        key = json.dumps([url.scheme, host, normalized_port, url.username if url.scheme == "ssh" else None,
                          path, url.query, url.fragment], separators=(",", ":"))
    return key


def repository_key(folder: Path) -> str | None:
    common = _git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
    seen = set()
    while common:
        directory = Path(common).resolve()
        if directory in seen or len(seen) >= 32:
            raise ProjectIdentityError("Set a direct Git origin to resolve this chain of local repositories.")
        seen.add(directory)
        raw = _git(folder, "remote", "get-url", "origin")
        target = _remote_target(raw) if raw else None
        if isinstance(target, str):
            return "repo-" + hashlib.sha256(target.encode()).hexdigest()
        if target is None:
            return _local_key(directory)
        top = _git(folder, "rev-parse", "--show-toplevel")
        folder = ((Path(top) if top else directory) / target).resolve()
        # A Git local transport accepts the repository root or its Git directory.
        # Avoid discovering an unrelated ancestor of a missing origin.
        if not ((folder / ".git").exists() or (folder / "HEAD").is_file()):
            return _local_key(directory)
        common = _git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if not common:
            return _local_key(directory)
    return None


def thread_project(conn: sqlite3.Connection, session_id: str, folder: Path, *, replay: bool = False) -> str | None:
    row = conn.execute(
        "SELECT memory_scope FROM chat_log WHERE session_id = ? AND memory_scope IS NOT NULL LIMIT 1",
        (session_id,),
    ).fetchone()
    if replay and row is None:
        return None  # No project binding for an older or ordinary ACP thread.
    project = repository_key(folder)
    if row and row["memory_scope"] != (project or "personal"):
        raise ProjectIdentityError("The repository for this thread changed. Start a new Waku thread in this repository.")
    return project
