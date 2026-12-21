"""The one checked file reader of the plugin, and the directory check it uses.

The configuration file, the token files and the queue-limit file are all read here and nowhere else. A file is
opened without following a symbolic link, and must be a regular file, owned by the user running the plugin (or root,
where the caller says so), with none of the permission bits the caller forbids, in a directory that group and others
cannot write, and not longer than the caller's limit. A file that only its owner can write is still replaceable by
anyone who can write its directory: they can swap the file for another one. Only the file's own parent is checked,
not every ancestor (README says so).
"""

from __future__ import annotations

import os
import stat

OWNER_ONLY = 0o077  # a secret: no permission bit for group or others
NOT_WRITABLE = 0o022  # a file that decides something: group and others cannot write it


class FileProblem(Exception):
    """Why a file cannot be trusted. The text names no path and no value, and reads as `it ...`."""


def parent_problem(path: str) -> str | None:
    """Why the directory holding `path` cannot be trusted, or None. The text names no path and no value."""
    parent = os.path.dirname(os.path.abspath(path))
    try:
        info = os.stat(parent)
    except OSError:
        return "its directory cannot be read"
    if not stat.S_ISDIR(info.st_mode):
        return "its directory is not a directory"
    if info.st_mode & 0o022:
        return "its directory is writable by group or others"
    if info.st_uid not in (os.getuid(), 0):
        return "its directory is owned by another user"
    return None


def read_checked(
    path: str,
    *,
    max_bytes: int,
    forbid_mode: int,
    root_may_own: bool = False,
) -> bytes:
    """The bytes of a file that passed every check, or `FileProblem`. `forbid_mode` is the set of permission bits that
    refuse the file (`OWNER_ONLY` or `NOT_WRITABLE`); `root_may_own` lets root own it as well as the running user."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        raise FileProblem("it cannot be opened (missing, or a symbolic link)") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileProblem("it is not a regular file")
        owners = (os.getuid(), 0) if root_may_own else (os.getuid(),)
        if info.st_uid not in owners:
            raise FileProblem("it is not owned by the user running the plugin (owner)")
        if info.st_mode & forbid_mode:
            raise FileProblem(
                "it is readable by group or others; use mode 600"
                if forbid_mode & 0o044
                else "it is writable by group or others"
            )
        try:
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(max_bytes + 1)
        except OSError:
            raise FileProblem("it cannot be read") from None
    finally:
        os.close(fd)
    problem = parent_problem(path)
    if problem:
        raise FileProblem(problem)
    if len(data) > max_bytes:
        raise FileProblem("it is larger than expected")
    return data
