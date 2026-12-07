"""(Ownership: the supervisor's trust boundary, stated; cheap checks) The checks a supervised launch passes before
anything of it exists. DESIGN_NOTES "The supervisor's trust boundary (stated; cheap checks)" has the limit they sit
under: the node, the shim and every supervised CLI run as the SAME user, so nothing here is a security boundary. These
catch ACCIDENTS (a CLI told to edit the very runtime that supervises it), and a runtime other users could change. They
are a sanity check, not attestation: they look at the disk once, at the launch, and prove nothing about the bytes a
later exec loads.

- B1, the runtime outside the checkout: a launch whose checkout (the CLI's working directory, resolved) holds, or is
  inside, any runtime DIRECTORY (the package root the shim will import from; the package directory at its resolved
  target), or holds any runtime FILE (each package file the shim loads, at its resolved target; the interpreter the
  shim will run, by the path it is started by, with its directory resolved, and at that path's resolved target), is
  refused (`SharesCheckout`), naming the component (`runtime_components`; review round 1, R1).
- B2, a small FIXED set of six runtime paths, each judged at its resolved target: the four package source files the
  shim loads (`groupshim.py`, `__init__.py`, `node_groups.py`, `hostlog.py` under `<package root>/agent_comms`), the
  package directory and the interpreter's resolved target. Any of them group- or world-writable is refused
  (`WritableRuntime`), and so is one of the four package files with more than one hard link (`linked-elsewhere`,
  review round 5, V3); missing, or not a regular file (a directory for the package), is refused too
  (`UnresolvableRuntime`). Ownership is NOT judged: a root-owned system interpreter, or a venv's `python` symlink to
  an interpreter owned by someone else, passes. The directories ABOVE these objects are not judged (the symlink's
  own directory included): see DESIGN_NOTES.

Containment (`within`) is exact: on real paths resolved as the kernel resolves them (`os.path.realpath` alone: each
symlink before the `..` that follows it; review round 5, V1), by path COMPONENTS (`/a/bc` is not inside `/a/b`), and
also by identity, so another spelling of the same directory is caught (a case variant on a case-insensitive volume,
or the Data volume's firmlinked path): some existing ancestor of the inner path (itself included) is the same file
(`st_dev`, `st_ino`) as the outer one.

Functions over paths (`stat` injectable; `os.path.realpath` makes its own `lstat` calls, which are not). No lock, no logging, no import of the package: `shimlaunch.launch`
calls `require` once, first, with no host lock held. The refusal is an exception whose `reason` and `what` are FACTS
(fixed short codes, never a path), and whose text carries no path either.
"""
from __future__ import annotations

import errno
import os
import stat as stat_mod
from pathlib import PurePosixPath
from typing import Callable

PACKAGE = "agent_comms"
SHIM_SOURCE = "groupshim.py"
# (Review round 1, R1) Every package file the shim's command loads (tests/test_shim_trust.py asks a child run as the
# bootstrap runs, and pins this list to what it loads); `__init__.py` and `groupshim.py` are also the two origins the
# bootstrap verifies. B1 examines each at its resolved target.
SHIM_PACKAGE_FILES = ("__init__.py", "groupshim.py", "node_groups.py", "hostlog.py")

# Reasons (facts: fixed codes naming the component, never a path)
HOLDS_PACKAGE_ROOT = "checkout-holds-package-root"
INSIDE_PACKAGE_ROOT = "checkout-inside-package-root"
HOLDS_PACKAGE_DIR = "checkout-holds-package-dir"
INSIDE_PACKAGE_DIR = "checkout-inside-package-dir"
HOLDS_SHIM_SOURCE = "checkout-holds-shim-source"
HOLDS_PACKAGE_FILE = "checkout-holds-package-file"
HOLDS_INTERPRETER = "checkout-holds-interpreter"
HOLDS_JOURNAL = "checkout-holds-journal"            # (Supervisor review fixes, R3 (i)) the node's own state
INSIDE_JOURNAL = "checkout-inside-journal"
HOLDS_MARKERS = "checkout-holds-markers"
INSIDE_MARKERS = "checkout-inside-markers"
WRITABLE = "group-or-world-writable"
LINKED = "linked-elsewhere"         # (review round 5, V3) a package source file with more than one hard link
UNRESOLVABLE = "unresolvable"
WRONG_KIND = "wrong-kind"

# What a reason is about (facts: fixed names, never a path)
PACKAGE_ROOT = "package root"
PACKAGE_DIR = "package directory"
SHIM_FILE = "shim source"
INTERPRETER = "interpreter"
INTERPRETER_TARGET = "interpreter target"
JOURNAL = "journal directory"
MARKERS = "marker directory"

StatFn = Callable[[str], os.stat_result]


class Untrusted(PermissionError):
    """A supervised launch refused before anything of it exists. `reason` and `what` are facts (fixed codes)."""

    def __init__(self, reason: str, what: str):
        super().__init__(errno.EPERM, f"supervised launch refused: {reason} ({what})")
        self.reason, self.what = reason, what


class SharesCheckout(Untrusted):
    """B1: the checkout and the runtime overlap."""


class WritableRuntime(Untrusted):
    """B2: a runtime path is group- or world-writable."""


class UnresolvableRuntime(Untrusted):
    """B2: a runtime path is missing, or not the kind of file it must be."""


def resolved(path: str) -> str:
    """The resolved real path, AS THE KERNEL RESOLVES A VALID PATH (review round 5, V1): `os.path.realpath` alone, which
    follows each symlink before applying the `..` after it, as `chdir` and `os.stat` do. Never `abspath` first: that
    collapses `..` as text, before the symlink it follows. A relative path is resolved against this process's working
    directory. (Review round 6) The equivalence is for paths that exist: non-strict `realpath` still answers for a
    missing component or a symlink loop, which `chdir` rejects, so such a checkout never runs a CLI whatever this
    answers."""
    return os.path.realpath(path)


def named(path: str) -> str:
    """The path as named, its directory resolved (as the kernel does) but not its last component: where a symlink
    itself sits. On the path as given (review round 5, V1)."""
    return os.path.join(resolved(os.path.dirname(path)), os.path.basename(path))


def within(inner: str, outer: str, *, stat: StatFn = os.stat) -> bool:
    """Whether `inner` is `outer` or below it. Both are resolved real paths. By path components; else by identity: some
    existing ancestor of `inner` (itself included) is the same file as `outer`. An `outer` that cannot be stat'd is
    judged by its components alone."""
    i, o = PurePosixPath(inner).parts, PurePosixPath(outer).parts
    if i[:len(o)] == o:
        return True
    try:
        ost = stat(outer)
    except OSError:
        return False
    p = inner
    while True:
        try:
            st = stat(p)
        except OSError:
            st = None
        if st is not None and (st.st_dev, st.st_ino) == (ost.st_dev, ost.st_ino):
            return True
        parent = os.path.dirname(p)
        if parent == p:
            return False
        p = parent


def runtime_components(package_root: str, interpreter: str) -> list[tuple[str, str, str, str | None]]:
    """(Review round 1, R1) B1's components, each a resolved path: (what, path, the reason when the checkout holds
    it, the reason when the checkout is inside it, or None). A DIRECTORY (the package root; the package directory at
    its resolved target) is refused both ways; a FILE (each package file the shim loads, at its resolved target; the
    interpreter by name and at its resolved target) only when the checkout holds it, since nothing can be inside a
    file."""
    pkg = os.path.join(package_root, PACKAGE)
    out = [(PACKAGE_ROOT, resolved(package_root), HOLDS_PACKAGE_ROOT, INSIDE_PACKAGE_ROOT),
           (PACKAGE_DIR, resolved(pkg), HOLDS_PACKAGE_DIR, INSIDE_PACKAGE_DIR)]
    for name in SHIM_PACKAGE_FILES:
        out.append((SHIM_FILE, resolved(os.path.join(pkg, name)), HOLDS_SHIM_SOURCE, None) if name == SHIM_SOURCE
                   else (f"package file {name}", resolved(os.path.join(pkg, name)), HOLDS_PACKAGE_FILE, None))
    out += [(INTERPRETER, named(interpreter), HOLDS_INTERPRETER, None),
            (INTERPRETER_TARGET, resolved(interpreter), HOLDS_INTERPRETER, None)]
    return out


def state_components(journal_dir: str | None, marker_dir: str | None) -> list[tuple[str, str, str, str | None]]:
    """(Supervisor review fixes, R3 (i)) The node's own supervision state as two more B1 DIRECTORIES, each refused both
    ways: a checkout that holds the journal or the marker directory (a `git clean -xfd` there would delete a launch's
    record or its proof), or is inside one. Resolved like the runtime's (a directory not made yet resolves as named)."""
    out = []
    if journal_dir is not None:
        out.append((JOURNAL, resolved(journal_dir), HOLDS_JOURNAL, INSIDE_JOURNAL))
    if marker_dir is not None:
        out.append((MARKERS, resolved(marker_dir), HOLDS_MARKERS, INSIDE_MARKERS))
    return out


def shares_checkout(cwd: str, package_root: str, interpreter: str, *,
                    stat: StatFn = os.stat, journal_dir: str | None = None,
                    marker_dir: str | None = None) -> tuple[str, str] | None:
    """B1: (reason, what) for the first runtime component (or, R3, supervision state directory) the checkout `cwd`
    holds, or (a directory) is inside; else None."""
    c = resolved(cwd)
    for what, path, holds, inside in (runtime_components(package_root, interpreter)
                                      + state_components(journal_dir, marker_dir)):
        if within(path, c, stat=stat):
            return holds, what
        if inside is not None and within(c, path, stat=stat):
            return inside, what
    return None


def runtime_paths(package_root: str, interpreter: str) -> list[tuple[str, str, Callable[[int], bool]]]:
    """B2's fixed set: (what, resolved path, the kind it must be). (Review round 3, R5) With every package file the
    shim loads, so a MISSING source among the four is refused here (`UnresolvableRuntime`, `unresolvable`), and the
    node side examines the same four files the bootstrap requires as source."""
    return [(SHIM_FILE, resolved(os.path.join(package_root, PACKAGE, SHIM_SOURCE)), stat_mod.S_ISREG),
            (PACKAGE_DIR, resolved(os.path.join(package_root, PACKAGE)), stat_mod.S_ISDIR),
            (INTERPRETER_TARGET, resolved(interpreter), stat_mod.S_ISREG)] + [
        (f"package file {name}", resolved(os.path.join(package_root, PACKAGE, name)), stat_mod.S_ISREG)
        for name in SHIM_PACKAGE_FILES if name != SHIM_SOURCE]


def writable_runtime(package_root: str, interpreter: str, *,
                     stat: StatFn = os.stat) -> tuple[str, str] | None:
    """B2: (reason, what) for the first path of the fixed set that is missing, of the wrong kind, or group- or
    world-writable, or (review round 5, V3) one of the four package source files with more than one hard link (a
    write through another name, in a checkout say, would change it); else None. The owner is not judged; nor is the
    interpreter's link count (`/usr/bin/python3` has many) or a directory's."""
    single_linked = {SHIM_FILE} | {f"package file {name}" for name in SHIM_PACKAGE_FILES}
    for what, path, kind in runtime_paths(package_root, interpreter):
        try:
            st = stat(path)
        except OSError:
            return UNRESOLVABLE, what
        if not kind(st.st_mode):
            return WRONG_KIND, what
        if stat_mod.S_IMODE(st.st_mode) & 0o022:
            return WRITABLE, what
        if what in single_linked and st.st_nlink != 1:
            return LINKED, what
    return None


def check(cwd: str, package_root: str, interpreter: str, *, stat: StatFn = os.stat, journal_dir: str | None = None,
          marker_dir: str | None = None) -> Untrusted | None:
    """B1, then B2: the refusal (not raised), or None when the launch may go on. `journal_dir`, `marker_dir`: the
    launch's own supervision state (R3), judged with B1."""
    found = shares_checkout(cwd, package_root, interpreter, stat=stat, journal_dir=journal_dir, marker_dir=marker_dir)
    if found is not None:
        return SharesCheckout(*found)
    found = writable_runtime(package_root, interpreter, stat=stat)
    if found is not None:
        cls = WritableRuntime if found[0] in (WRITABLE, LINKED) else UnresolvableRuntime
        return cls(*found)
    return None


def require(cwd: str, package_root: str, interpreter: str, *, stat: StatFn = os.stat, journal_dir: str | None = None,
            marker_dir: str | None = None) -> None:
    """`check`, raising its refusal."""
    refusal = check(cwd, package_root, interpreter, stat=stat, journal_dir=journal_dir, marker_dir=marker_dir)
    if refusal is not None:
        raise refusal
