"""Run a command inside a private mount namespace with injected virtual files.

agedum builds the harness's native layout in a throwaway dir, then runs the target
command under ``bwrap`` so those files appear at their expected paths for that
process (and its children) only — the real tree and ``$HOME`` are untouched. The
`Plan`'s binds are *absolute* targets, so the same mechanism places project-scope
files in the tree (``./CLAUDE.md``) and global-scope files under the user's Claude
dir (``~/.claude/...``). Harness-agnostic: every CLI just reads files.

Two safety rules, both validated empirically:

* An in-project target shares the *real, shared* ``.git`` of the project, so a
  `git add`/`commit` inside the namespace writes to the real repo. We **refuse to
  inject over a git-tracked path**; injected targets must be untracked + gitignored.
* bwrap creates mountpoints on the real filesystem, leaving empty (0-byte / empty
  dir) **stubs** after exit. We sweep the ones we created (a target or a parent dir
  that did not exist before the run).
"""

from __future__ import annotations

import glob
import os
import subprocess
from pathlib import Path

from agedum.harness import Plan, Sandbox

# The token a sandbox ``read_write`` template expands to the project root.
PROJECT_ROOT_TOKEN = "${PROJECT_ROOT}"

# Root-owned files appear as nobody's in the user namespace, and ssh refuses to run when a
# drop-in it includes from here is owned by neither root nor the user.
SSH_CONFIG_DROPIN_DIR = Path("/etc/ssh/ssh_config.d")


class LauncherError(RuntimeError):
    """A launch could not proceed safely (e.g. tracked target, or bwrap missing)."""


def _effective_binds(plan: Plan) -> list[tuple[Path, Path]]:
    """Expand each *directory* bind one level so it overlays rather than masks its target.

    A whole-dir ``--ro-bind src target`` replaces the entire view of ``target``, hiding
    anything already there. The only directory binds agedum emits are skill trees, and we
    want to inject exactly the skills agedum ships while leaving hand-authored skills
    already in the target dir (``~/.config/opencode/skills/``, ``~/.claude/skills/``, …)
    visible. Binding each child at ``target/<child>`` does that: agedum's skill folders
    replace any same-named on-disk folder, but unrelated siblings show through the
    underlying real dir. File binds (CLAUDE.md / AGENTS.md) pass through unchanged.
    """
    expanded: list[tuple[Path, Path]] = []
    for src, target in plan.binds:
        if src.is_dir():
            expanded += [(child, target / child.name) for child in sorted(src.iterdir())]
        else:
            expanded.append((src, target))
    return expanded


def _resolve_rw(raw: str, project_root: Path) -> list[Path]:
    """Resolve a sandbox ``read_write`` template to absolute paths.

    Expands ``${PROJECT_ROOT}`` to the root passed in (in sandbox context the launch
    directory — see :func:`writable_roots`), ``$VAR`` from the environment, and a
    leading ``~`` to the home dir. If the result holds a shell glob metacharacter
    (``*`` / ``?`` / ``[``) it is expanded against the filesystem and **every existing match**
    is returned, sorted (``~/src/*`` → each immediate child of ``~/src``); an unmatched glob
    contributes nothing. A plain (non-glob) template returns its single literal path whether or
    not it exists, matching the pre-glob behaviour."""
    expanded = raw.replace(PROJECT_ROOT_TOKEN, str(project_root))
    resolved = str(Path(os.path.expandvars(expanded)).expanduser())
    if any(char in resolved for char in "*?["):
        return [Path(match) for match in sorted(glob.glob(resolved))]
    return [Path(resolved)]


def _nearest_existing_dir(path: Path) -> Path:
    """Find an existing directory from which Git can inspect a not-yet-created target."""
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def writable_roots(plan: Plan, sandbox: Sandbox) -> list[Path]:
    """The directories a write-confinement launch mounts read-write.

    The union of four sources, de-duplicated with descendants dropped (a parent bind
    already makes them writable):

    * the **launch directory** — the harness's working tree, where the agent works;
    * the **exact parent of every injected target** — prepared before mounting, so no
      arbitrary existing ancestor becomes writable on a fresh installation;
    * the **harness's own state/config dir(s)** (``plan.writable_dirs``) — so it can persist
      sessions/settings/auth (e.g. ``~/.cline`` for Cline, ``~/.claude`` for Claude Code)
      whether or not an injection happens to land under it (:func:`run_virtualfs` creates any
      that are missing so the bind can land);
    * each ``sandbox.read_write`` entry, resolved (and glob-expanded) to zero or more paths —
      extra data the agent may modify.

    The root grant is the **current working directory**, never the walked-up project root
    (the nearest ancestor holding ``AGENTS.md``/``.agents``/``.git``, which is still used to
    locate sources and injection targets). The walk can land on ``$HOME`` — home is never a
    project, yet ``~/.agents`` or ``~/.git`` match it — and a home-rooted grant would mount
    the **whole home** writable. The launch dir is where the harness actually works; broader
    grants (``~/src/*``, …) ride the ``readWrite`` templates, and ``${PROJECT_ROOT}`` in a
    template likewise expands to the launch dir.

    ``/tmp`` is writable separately (a private tmpfs), not via this list.
    """
    cwd = Path.cwd().resolve()
    roots: list[Path] = [cwd]
    for _, target in _effective_binds(plan):
        if target.parent.resolve() != target.parent.absolute():
            raise LauncherError(f"refusing symlinked injection parent '{target.parent}'")
        roots.append(target.parent)
    roots += plan.writable_dirs
    for raw in sandbox.read_write:
        roots += _resolve_rw(raw, cwd)
    return _dedupe_roots(roots)


def _dedupe_roots(paths: list[Path]) -> list[Path]:
    """Drop duplicates and any path nested under another in the list, keeping first-seen
    order — a parent ``--bind`` already covers everything beneath it."""
    seen: list[Path] = []
    for path in paths:
        if path not in seen:
            seen.append(path)
    return [p for p in seen if not any(p != other and p.is_relative_to(other) for other in seen)]


def build_bwrap_argv(
    plan: Plan,
    command: list[str],
    *,
    sandbox: Sandbox | None = None,
) -> list[str]:
    """Compose the ``bwrap`` argv: bind each compiled tree at its absolute target.

    Without an enabled ``sandbox`` (the default) the whole host is bound **read-write**
    (``--dev-bind / /``) and only the injected files are read-only — the namespace isolates
    *what the harness reads as config*, not the filesystem. With an enabled ``sandbox``
    (write-confinement) the host is bound **read-only**, only :func:`writable_roots` (plus a
    private ``/tmp``) are writable, and ``--dev`` / ``--proc`` supply the device and process
    mounts a read-only root would otherwise lack — so the harness cannot modify files
    outside its working set (the launch dir + declared grants).

    Directory binds are overlaid per-child (see :func:`_effective_binds`) so a skills bind
    adds agedum's skills without erasing hand-authored ones already in the target dir.
    ``safe_overrides`` are tmpfs-shadowed — an empty mount hides the real path without
    touching disk. The host's ssh drop-in directory is shadowed the same way in both modes."""
    if sandbox is not None and sandbox.enabled:
        argv = [
            "bwrap", "--ro-bind", "/", "/",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        ]  # fmt: skip
        for writable in writable_roots(plan, sandbox):
            argv += ["--bind", str(writable), str(writable)]
    else:
        argv = ["bwrap", "--dev-bind", "/", "/"]
    for override_target in sorted(plan.safe_overrides):
        argv += ["--tmpfs", str(override_target)]
    # Only when present: bwrap would otherwise create the mountpoint on the host. Resolved:
    # bwrap cannot mount over a symlink.
    if SSH_CONFIG_DROPIN_DIR.is_dir():
        argv += ["--tmpfs", str(SSH_CONFIG_DROPIN_DIR.resolve())]
    for src, target in _effective_binds(plan):
        argv += ["--ro-bind", str(src), str(target)]
    argv += ["--", *command]
    return argv


def _git_tracked(project_root: Path, target: str) -> bool:
    """Inspect the target's actual worktree, independent of instruction-source roots."""
    absolute = (project_root / target).absolute()
    directory = _nearest_existing_dir(absolute.parent).resolve()
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment["LC_ALL"] = "C"
    ownership = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
        capture_output=True,
        env=environment,
    )
    if ownership.returncode != 0:
        if ownership.stderr.startswith(
            (
                b"fatal: not a git repository (or any of the parent directories):",
                b"fatal: not a git repository (or any parent up to mount point ",
            )
        ):
            return False
        raise LauncherError(f"cannot inspect Git ownership of '{absolute}'")
    root = Path(os.fsdecode(ownership.stdout).strip())
    resolved_target = absolute.parent.resolve() / absolute.name
    try:
        relative = resolved_target.relative_to(root)
    except ValueError as exc:
        raise LauncherError(f"unexpected Git ownership for '{absolute}'") from exc
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", f":(literal){relative}"],
        capture_output=True,
        env=environment,
    )
    if result.returncode != 0:
        raise LauncherError(f"cannot inspect Git index for '{absolute}'")
    return bool(result.stdout)


def assert_safe(project_root: Path, plan: Plan) -> None:
    """Refuse to overlay a path tracked by its actual worktree, including global targets.

    The check runs over the *effective* (per-child) binds, not the raw dir-level ones:
    a skills dir is overlaid per-child (see :func:`_effective_binds`), so a tracked but
    unrelated sibling (e.g. a hand-authored skill versioned in the repo) is never masked
    and must not block the launch — only a target agedum would actually bind over does.
    Shadows are checked too: hiding tracked files can stage deletions in the shared index.
    Unexpected Git inspection failures refuse the launch."""
    for target in [*(target for _, target in _effective_binds(plan)), *plan.safe_overrides]:
        if _git_tracked(project_root, str(target)):
            raise LauncherError(
                f"refusing to inject over git-tracked path '{target}': it must be "
                f"untracked and gitignored (the namespace shares the real .git, so "
                f"injected content over a tracked file could be committed). Untrack it "
                f"first — `git rm --cached '{target}'` — and add it to .gitignore."
            )


def _cleanup_candidates(plan: Plan) -> set[Path]:
    """Paths bwrap may have stubbed on the host. We union two levels because skills binds
    are overlaid per-child:

    * **dir-level** (``plan.binds``) — a skills target ``.claude/skills`` and its parent
      ``.claude``: the dirs bwrap may create to hold the bind;
    * **per-child** (:func:`_effective_binds`) — ``.claude/skills/<name>``: the empty stub
      bwrap leaves for an overlaid skill that has no on-disk counterpart.

    ``safe_overrides`` (tmpfs shadows) are candidates too: bwrap creates their mountpoint
    dirs just like bind targets, so shadowing a path that does not exist (e.g. pi's
    ``.agents/skills`` in a project without one) would otherwise leave a stub behind.

    The sweep is deepest-first and skips anything that pre-existed, so listing a real dir
    (e.g. a user's ``~/.config/opencode/skills`` that already held skills) is harmless — it
    is never removed."""
    candidates: set[Path] = set()
    for target in (
        *(target for _, target in (*plan.binds, *_effective_binds(plan))),
        *plan.safe_overrides,
    ):
        candidates.add(target)
        candidates.add(target.parent)
    return candidates


def _ensure_writable_dirs(plan: Plan) -> None:
    """Prepare exact injection parents and harness state directories before mounting.

    bwrap cannot ``--bind`` a path that does not exist, so a harness whose state dir has never
    been created (a fresh machine) would fail to mount it writable. Only called on the
    real-run path under an enabled sandbox — never from :func:`writable_roots`, so ``--dry-run``
    stays side-effect-free."""
    parents = [target.parent for _, target in _effective_binds(plan)]
    for parent in parents:
        if parent.resolve() != parent.absolute():
            raise LauncherError(f"refusing symlinked injection parent '{parent}'")
    for path in [*plan.writable_dirs, *parents]:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)


def run_virtualfs(
    project_root: Path,
    plan: Plan,
    command: list[str],
    *,
    close_stdin: bool = False,
    sandbox: Sandbox | None = None,
) -> int:
    """Run `command` with `plan` injected; return its exit code. Sweeps stub mountpoints.

    ``close_stdin`` redirects the child's stdin to ``/dev/null``. A non-interactive
    ``--run`` reads its whole task from argv and must never block waiting on input it will
    never get — opencode's ``run`` subcommand otherwise hangs forever on an open, non-tty
    stdin (e.g. a pipe). Interactive launches (a bare provider or ``--prompt``) keep the
    inherited stdin so the live session can read keystrokes.

    ``sandbox`` (when enabled) switches the launch to write-confinement: the host is mounted
    read-only and only the working set is writable (see :func:`build_bwrap_argv`).
    """
    assert_safe(project_root, plan)
    if sandbox is not None and sandbox.enabled:
        _ensure_writable_dirs(plan)
    argv = build_bwrap_argv(plan, [*command, *plan.extra_args], sandbox=sandbox)
    candidates = _cleanup_candidates(plan)
    pre_existing = {p: p.exists() for p in candidates}
    stdin = subprocess.DEVNULL if close_stdin else None
    try:
        return subprocess.run(argv, stdin=stdin).returncode
    except FileNotFoundError as exc:
        raise LauncherError(
            "bwrap (bubblewrap) is required for the virtual-FS launch but was not found "
            "on PATH — install it (e.g. `apt install bubblewrap`)."
        ) from exc
    finally:
        _sweep_stubs(candidates, pre_existing)


def _sweep_stubs(candidates: set[Path], pre_existing: dict[Path, bool]) -> None:
    # Deepest first, so a `.claude/skills` stub is removed before its `.claude` parent.
    for path in sorted(candidates, key=lambda p: len(p.parts), reverse=True):
        if pre_existing.get(path):
            continue  # was real before the run — never ours to remove
        try:
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
            elif path.is_file() and path.stat().st_size == 0:
                path.unlink()
        except OSError:
            pass
