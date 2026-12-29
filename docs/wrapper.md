---
title: Wrapper mode · agedum
description: Wrapper mode (agedum --wrapper <harness> -- <command>) compiles the agent-neutral source into a harness's native layout and runs your command inside a private mount namespace where the compiled files appear at their expected paths.
---

# Wrapper mode

```text
agedum --wrapper <harness> [--sandbox] [--rw-dir DIR]... [--dry-run] -- <command> [args...]
```

Wrapper mode runs **any command** inside a private mount namespace where the
agent-neutral [source](source-shape.md) has been compiled to the chosen harness's native
layout and injected at the paths that harness already reads. It is the low-level entry
that [provider mode](provider.md) (`agedum <name>`, the normal way to launch) builds on —
provider mode is wrapper mode plus a resolved provider environment.

Reach for `--wrapper` directly only to front a harness with the injected context but **no
provider env** — e.g. native Claude with your own login — or to inspect what gets injected
with `--dry-run`.

```bash
agedum --wrapper claude   -- claude -p "…"     # render for Claude, run claude
agedum --wrapper kimi     -- kimi -p "…"       # render for kimi, run kimi
agedum --wrapper opencode -- opencode run "…"  # render for opencode, run opencode
agedum --wrapper cline    -- cline task "…"    # render for Cline, run cline
```

## Context and command are decoupled

The invocation has two halves split by a literal `--`:

- **before `--`** — `--wrapper <harness>` picks the **format** to compile to
  (`claude` / `kimi` / `opencode` / `cline` / `reasonix` / `aider` / `pi` / `codex`), plus the
  optional `--dry-run`.
- **after `--`** — the **command**, run verbatim, including its own binary and flags.
  agedum does not parse or rewrite it (a harness may get extra flags *appended* — see its
  page). `--wrapper=claude` is also accepted; an unknown harness or option is an error.

So the flag chooses what context the process sees, and everything after `--` is yours.

## How a harness resolves the source

Each `--wrapper <harness>` selects a **compiler**. A compiler renders the project and
global [scopes](source-shape.md#scopes) into the harness's native layout and produces a *plan*: a set
of `(compiled-file → mount-target)` binds, plus any extra arguments to append to your
command. The [launcher](internals.md) injects the binds into the namespace and runs the
command. Every harness disposes of each source in one of three ways:

| Disposition | Meaning |
|---|---|
| **injected** (`→ <dest>`) | agedum writes a compiled copy and binds it at the path the harness reads (e.g. Claude's `CLAUDE.md`, every harness's skills dir). |
| **read in place** | the harness reads the file natively at its source location, so agedum injects nothing over it. kimi, opencode, cline, reasonix, pi, and codex read the **project** `AGENTS.md` this way. |
| **appended flag** | aider's `--read` points to each scope's read-only bound cache path (aider reads no `AGENTS.md` natively). |

Two rules hold for every harness:

- **Each scope lands at its own native location** — the project and global sources are
  never concatenated into one file. The harness reads both and applies its own precedence,
  exactly as if you had authored them by hand. See [Scopes](source-shape.md#scopes).
- **Per-harness overlays are applied** — for skills, the base `SKILL.md` is merged with an
  optional [`SKILL.<harness>.md`](source-shape.md#skillharnessmd-per-harness-overlay); for
  the **global** `AGENTS.md`, an optional sibling
  [`AGENTS.<harness>.md`](source-shape.md#agentsharnessmd-per-harness-overlay-user-scope)
  is merged on. An overlay for a different harness is skipped.

The exact binds, targets, and any appended flags differ per harness — that is what each
harness page documents:

| Harness | Wrapper resolution | Provider config |
|---|---|---|
| Claude | [details](harnesses/claude.md#wrapper-resolution) | [details](harnesses/claude.md#provider-config) |
| kimi | [details](harnesses/kimi.md#wrapper-resolution) | [details](harnesses/kimi.md#provider-config) |
| opencode | [details](harnesses/opencode.md#wrapper-resolution) | [details](harnesses/opencode.md#provider-config) |
| Cline | [details](harnesses/cline.md#wrapper-resolution) | [details](harnesses/cline.md#provider-config) |
| reasonix | [details](harnesses/reasonix.md#wrapper-resolution) | [details](harnesses/reasonix.md#provider-config) |
| aider | [details](harnesses/aider.md#wrapper-resolution) | [details](harnesses/aider.md#provider-config) |
| pi | [details](harnesses/pi.md#wrapper-resolution) | [details](harnesses/pi.md#provider-config) |
| codex | [details](harnesses/codex.md#wrapper-resolution) | [details](harnesses/codex.md#provider-config) |

## Inspect without running — `--dry-run` { #dry-run }

Put `--dry-run` before `--` to compile the source and print the plan — the bind targets
and any appended args — without launching:

```bash
agedum --wrapper claude --dry-run -- claude   # list the injected virtual files, don't run
```

The output groups the dispositions by scope (project / global); the same view
[provider mode](provider.md#dry-run) shows, minus the resolved environment. With
`--sandbox`, it also lists the writable set (see below).

## Filesystem sandbox — `--sandbox` { #sandbox }

By default the launched command shares your whole filesystem **read-write** — the mount
namespace isolates only *what the harness reads as config*, not where it can write. Pass
`--sandbox` to switch to **write-confinement**: the host is mounted **read-only**, and the
command can write only to

- the **launch directory** — the current dir it was launched in (the walked-up project root
  still locates sources and injection targets, but is never the writable grant, so launching
  from a dir under `$HOME` with no closer project cannot mount the whole home writable);
- the **harness's own state/config dir** — for sessions, writable settings, and auth
  (e.g. `~/.claude` for Claude Code, `~/.cline` for Cline, `~/.codex` for Codex); agedum knows
  each harness's dir and grants it write access (creating it if missing), whether or not the
  harness injects anything under it; individual injected files remain read-only;
- the exact parent of every injection target, prepared before mounting (never an arbitrary existing ancestor);
- a private **`/tmp`** (a fresh tmpfs, discarded on exit);
- any directory you add with **`--rw-dir DIR`** (repeatable; passing it implies `--sandbox`).
  A `DIR` holding a shell glob (`*`, `?`, `[…]`) is expanded to each existing match, so
  `--rw-dir '~/src/*'` makes every immediate subdirectory of `~/src` writable.

Other host paths are mounted read-only. This is not a confidentiality, network, process,
credential, or API-access boundary; it does not authorize production access.

```bash
agedum --wrapper claude --sandbox -- claude -p "…"            # confine writes to the launch dir
agedum --wrapper claude --rw-dir ~/scratch -- claude -p "…"   # + a writable scratch dir
```

`--dry-run` prints the resolved writable set under a `sandbox · write-confinement` heading,
so you can see exactly what the command will be able to write before launching. A `--rw-dir`
that already lives inside the launch directory is folded in — a parent bind covers it.

This confines the **filesystem** only: the network is untouched, so the harness still reaches
its model endpoint. Like all of wrapper mode it is Linux-only and relies on `bwrap`.

## ssh inside a launch

With or without `--sandbox`, agedum hides the host's `/etc/ssh/ssh_config.d/` behind an empty
mount, because `ssh` would normally reject the files in it. Host-wide ssh settings from that drop-in
directory therefore do not apply inside agedum launches; `~/.ssh/config` does. See
[Internals](internals.md#the-mount-namespace) for the reason.

## Temporary context and host writes

Read-only compiled content is staged temporarily and exposed at its target only inside the
launched process's [mount namespace](internals.md). This is **not** a no-writes guarantee:
`bwrap` can create empty mountpoint stubs, which agedum sweeps only when newly created and
still empty. Sandbox preparation creates exact injection parents and harness state directories
that can remain; the harness can write state and transcript files in its writable set.
Provider mode can additionally persist writable Kimi/Cline config seeds. agedum refuses to
overlay a git-tracked path; keep targets gitignored as an operator prerequisite, not an
enforced gate. Wrapper mode is **Linux-only** and needs `bwrap`
([bubblewrap](https://github.com/containers/bubblewrap)) on `PATH`.

## Behaviour when no source is found

If neither the project nor the global [scope](source-shape.md#scopes) has any `AGENTS.md` or skills,
agedum prints a warning to stderr and still runs your command — just with nothing
injected. It never blocks the launch on an empty source.
