#!/usr/bin/env python3
"""Refine-Cycle installer: plugin + invocation-bound Hermes host capability.

Single cross-platform entry point (Python 3 standard library only).
install.sh / install.ps1 are thin wrappers that exec this file.

Usage:
  python install.py                 # install plugin + apply host patch
  python install.py --patch-only    # verify/apply only the host capability
  python install.py --plugin-only   # install only the plugin files
  python install.py --rollback      # restore host + remove plugin (per metadata)
  python install.py --status        # report detected state, change nothing
  python install.py --hermes-src PATH  # point at a specific Hermes checkout

Supported Hermes base: any clean checkout that one of the bundled route patches
(assets/invocation-route-*.patch) applies to, decided by trying each with
`git apply --check` rather than by pinning a commit -- a version test refuses
hosts a patch fits and accepts hosts it does not. The installer classifies the
host as stock / patched / partial / dirty / incompatible and refuses anything it
cannot handle instead of half-applying. Every mutation is preceded by a backup
recorded in rollback metadata.

The install also raises the Hermes memory budget from the stock 2200 characters to
4400, in config.yaml and in the host's config_defaults.py, because refine writes
into that store and the stock size was set for weaker models. Only a value still
at exactly the stock default is moved -- an operator's own number is never
overwritten -- and --rollback reverses the same one-number substitution.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
METADATA_NAME = "refine-install-metadata.json"
# Informational only. This is the base the first bundled patch was cut against;
# it is NOT a gate. Which bundled patch fits a given host is decided by trying
# each one with `git apply --check`, not by comparing this string to HEAD --
# Hermes moved 72 commits across the patch targets between v2026.8.16 and
# v2026.8.31, yet the 8.16 patch still lands 39 of its 40 hunks on 8.31, so a
# version test refuses hosts a patch fits and accepts hosts it does not. The
# gate this constant used to drive made a fresh install on 8.31 impossible.
EXPECTED_BASE_PREFIX = "df4b6514"
PATCHED_MARKER = "plugin_invocation_scope"

# Bundled route patches live here; each is cut against one Hermes base but may
# apply to others. Selection is by applicability (git apply --check), newest
# base first, so the most specific patch that fits wins.
PATCH_DIR = PLUGIN_DIR / "assets"
PATCH_GLOB = "invocation-route-*.patch"

# Each route patch owns its target topology and marker contract. Hermes 0.21
# moved two call paths and changed the auxiliary-client marker; treating all
# patches as one shared eight-file shape makes a correctly patched 0.21 host
# look partial and can trigger an unsafe reverse.
_LEGACY_MARKERS = {
    "agent/auxiliary_client.py": "_call_route_locked_once",
    "agent/plugin_llm.py": "bind_invocation",
    "agent/turn_context.py": "set_plugin_invocation_agent",
    "cli.py": "plugin_invocation_scope_for_agent",
    "gateway/run.py": "plugin_invocation_scope",
    "hermes_cli/plugins.py": "plugin_invocation_scope",
    "run_agent.py": "plugin_invocation_scope",
    "tui_gateway/methods_tools.py": "plugin_invocation_scope_for_agent",
}
_V021_MARKERS = {
    "agent/auxiliary_client.py": "call_llm_route_locked",
    "agent/plugin_llm.py": "bind_invocation",
    "agent/turn_context.py": "set_plugin_invocation_agent",
    "agent/turn_facade.py": "plugin_invocation_scope",
    "cli.py": "plugin_invocation_scope_for_agent",
    "gateway/run_inbound.py": "plugin_invocation_scope_for_agent",
    "hermes_cli/plugins.py": "plugin_invocation_scope",
    "tui_gateway/methods_tools.py": "plugin_invocation_scope_for_agent",
}
_V022_MARKERS = {
    rel: marker for rel, marker in _V021_MARKERS.items()
    if rel != "gateway/run_inbound.py"
}
_V022_MARKERS["gateway/run_inbound_hooks.py"] = "plugin_invocation_scope_for_agent"
PATCH_MARKERS = {
    "invocation-route-v2026.8.16.patch": _LEGACY_MARKERS,
    "invocation-route-v2026.8.31.patch": _LEGACY_MARKERS,
    "invocation-route-v0.21.0.patch": _V021_MARKERS,
    # Same nine files and markers as v0.21.0, re-anchored past the 0.21.1 release:
    # upstream inserted lines inside two of that patch's context windows (a
    # set_review_attended() pair in turn_context, track_in_interrupt_scope in
    # turn_facade). Both patches stay bundled because their bases are disjoint --
    # v0.21.0 is the one that fits the 0.21.1 release tag, this one fits main after
    # it. Selection is by applicability, so a host only ever gets the one that fits.
    "invocation-route-v2026.9.10.patch": _V021_MARKERS,
    # Same nine files and markers again, rebased onto the v2026.9.14 release, where
    # seven of the eight targets had moved. Upstream split plugin-command dispatch
    # out of a larger gateway method, so the session-key lookup there is the one
    # hunk rewritten rather than re-anchored; the patch's own test now drives that
    # dispatcher. The await-thread context copy it used to add to hermes_cli/plugins
    # is upstream now and is no longer part of the patch.
    "invocation-route-v2026.9.14.patch": _V021_MARKERS,
    # Same nine files and markers again, rebased onto main at 4e9d3c713a
    # (post-v2026.9.14): regenerated from a three-way apply of v2026.9.14,
    # with the conflict in tui_gateway/methods_tools.py resolved in favor of
    # the host's newer _session_home_scope (the patch only deletes it because
    # its base predates it; the patch's own additions are unchanged).
    "invocation-route-v2026.9.16.patch": _V021_MARKERS,
    # Same nine files and markers again, rebased onto main at 2e1afdf0ec
    # (0.21.4). Upstream now binds the session env around plugin slash
    # commands, on the gateway and in the TUI, in the exact spots the patch
    # binds the invocation route; both bindings are kept, the route nested
    # inside, and a sync command still sees the route on the gateway pool
    # because that pool copies the context. The patch's own gateway test now
    # drives the pool hop on a real thread.
    "invocation-route-v2026.9.23.patch": _V021_MARKERS,
    # Hermes main at 8bff64d6ed modernized collection type annotations in
    # plugin_llm and plugins. Same route contract and topology, new context.
    "invocation-route-v2026.10.9.patch": _V021_MARKERS,
    # Same route changes, regenerated with one context line after Hermes
    # unquoted MessageEvent in the adjacent gateway method annotation.
    "invocation-route-v2026.10.10.patch": _V021_MARKERS,
    # Dispatch moved to the hooks mixin; patch its real call site rather than
    # shadowing upstream methods back in run_inbound.py.
    "invocation-route-v2026.10.15.patch": _V022_MARKERS,
    "invocation-route-v2026.10.17.patch": _V022_MARKERS,
    # refine-bot: rebased onto Hermes main 3752497cc4 by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.10.18.patch": _V022_MARKERS,
    # refine-bot: rebased onto Hermes main 6e8adc7a46 by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.10.22.patch": _V022_MARKERS,
    # refine-bot: rebased onto Hermes main f1cf410733 by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.11.6.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main 8d7061f1a7 by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.11.8.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main 07ab784b57 by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.11.12.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main 2506f5b0a4 by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.11.24.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main dfcc6c9e9b by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.11.29.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main aad77673e5 by Antigravity (gemini-3.8-flash-high), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.11.29.1.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main 64d67d4cae by Antigravity (gemini-4-hydrogen-xhigh), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.12.8.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main 343ec41389 by Antigravity (gemini-4-hydrogen-xhigh), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.12.12.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main e5dda39772 by Antigravity (gemini-helium-medium), which changed the patch's logic, not only its anchoring.
    "invocation-route-v2026.12.22.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: `invocation-route-v2026.12.22.patch` rebased onto Hermes main 023e2eb54b by a 3-way apply; identical added and removed lines, one line of context.
    "invocation-route-v2026.12.23.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
    # refine-bot: rebased onto Hermes main 110042b2e1 by Antigravity (gemini-helium-medium).
    "invocation-route-v2026.12.25.patch": {"agent/auxiliary_client.py": "call_llm_route_locked", "agent/plugin_llm.py": "bind_invocation", "agent/turn_context.py": "set_plugin_invocation_agent", "agent/turn_facade.py": "plugin_invocation_scope", "cli.py": "plugin_invocation_scope_for_agent", "gateway/run_inbound_hooks.py": "plugin_invocation_scope_for_agent", "hermes_cli/plugins_context.py": "plugin_invocation_scope", "tui_gateway/methods_tools_plugin_commands.py": "plugin_invocation_scope_for_agent"},
}
PATCH_TEST_FILE = "tests/agent/test_plugin_invocation_route.py"

# Compatibility aliases for existing fixture builders. Shipped behavior below
# always resolves the topology from the selected patch.
PATCH_FILES = list(_LEGACY_MARKERS)
FILE_MARKERS = dict(_LEGACY_MARKERS)


def patch_markers(patch: Path | None) -> dict[str, str]:
    """Marker table for ``patch``; generated test patches use the legacy shape."""
    if patch is None:
        return FILE_MARKERS
    return PATCH_MARKERS.get(patch.name, FILE_MARKERS)


def patch_files(patch: Path | None) -> list[str]:
    return list(patch_markers(patch))


def patch_by_name(name: str | None) -> Path | None:
    if not name:
        return None
    candidate = PATCH_DIR / Path(name).name
    return candidate if candidate.is_file() else None


def patch_content_files(patch: Path | None) -> list[str]:
    """Every host path touched by ``patch``, parsed from its diff headers."""
    if patch is None or not patch.is_file():
        return patch_files(patch)
    touched: list[str] = []
    minus = ""
    for line in patch.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("--- "):
            minus = line[4:].split("\t", 1)[0].strip()
            continue
        if not line.startswith("+++ "):
            continue
        value = line[4:].split("\t", 1)[0].strip()
        path = minus if value == "/dev/null" else value
        if path.startswith(("a/", "b/")):
            path = path[2:]
        if path and path != "/dev/null" and path not in touched:
            touched.append(path)
    return touched or patch_files(patch)


def all_patch_target_files() -> list[str]:
    return sorted(
        {rel for markers in PATCH_MARKERS.values() for rel in markers}
        | {PATCH_TEST_FILE}
    )


ALL_PATCH_CONTENT = all_patch_target_files()


def _patch_sort_key(path: Path) -> tuple[int, ...]:
    """Numeric ordering of a patch's version. A lexical sort is wrong here.

    The names carry a dotted version (``invocation-route-v2026.8.31.patch``), and
    string order puts ``v2026.10.1`` before ``v2026.9.2`` because '1' < '9'.
    Sorting on the extracted integers keeps 10 after 9.
    """
    return tuple(int(n) for n in re.findall(r"\d+", path.name))


def patch_candidates() -> list[Path]:
    """Bundled route patches, newest base first.

    Newest first so the most specific patch that fits a host wins over an older
    one that also happens to apply -- e.g. on real v2026.8.31 both the 8.16 and
    the 8.31 patch check clean, and the 8.31 one is the right choice.
    """
    return sorted(PATCH_DIR.glob(PATCH_GLOB), key=_patch_sort_key, reverse=True)


def _git_apply_checks(src: Path, patch: Path, *reverse: str) -> bool:
    """True when `git apply --check [reverse] <patch>` succeeds (mutates nothing)."""
    r = run_git(src, "apply", "--check", *reverse, str(patch))
    return r.returncode == 0


def select_patch(src: Path) -> Path | None:
    """The newest bundled patch that applies cleanly to ``src``, or None.

    Decided by trying, not by pinning a commit: this is what makes a clean host
    on any base the patch fits installable, and a host the patch does not fit
    honestly refused.
    """
    for patch in patch_candidates():
        if _git_apply_checks(src, patch):
            return patch
    return None


def select_reverse_patch(src: Path) -> Path | None:
    """The newest bundled patch that reverses cleanly out of ``src``, or None.

    The reverse of a partially/fully applied host: the caller does not know which
    bundled patch was applied, so the one that reverse-checks clean is it. Newest
    first for the same reason as select_patch -- prefer the more specific base.
    """
    for patch in patch_candidates():
        if _git_apply_checks(src, patch, "-R"):
            return patch
    return None


def return_patch_targets_to_head(src: Path, patch: Path | None) -> tuple[int, list[str]]:
    """Put back the checkout's own version of every file ``patch`` touches.

    Only for an ``outdated`` host, after its backup is recorded. The route patch is
    an uncommitted change on top of the checkout, so HEAD holds the stock file; a
    file the patch created is not in HEAD and is removed. Nothing outside the
    patch's own files is touched.

    Returns ``(count, replaced)``, where ``replaced`` names the files whose working
    copy actually differed from HEAD. That list is the point: on a stock host the
    ``dirty`` state refuses to overwrite user work, but a host carrying markers
    never reaches that check -- the patch itself is the modification -- so this is
    the one path where a hand edit in a host file is replaced. The caller names the
    files and the snapshot that holds them instead of reporting a bare number.
    """
    count = 0
    replaced: list[str] = []
    for rel in patch_content_files(patch):
        tracked = run_git(src, "ls-files", "--error-unmatch", "--", rel).returncode == 0
        if tracked:
            # --quiet exits 1 when the working copy differs from HEAD. Read before
            # the checkout, because after it every file matches by definition.
            differed = run_git(src, "diff", "--quiet", "HEAD", "--", rel).returncode != 0
            r = run_git(src, "checkout", "HEAD", "--", rel)
            if r.returncode != 0:
                fail(f"could not restore {rel} from the checkout: {r.stderr.strip()}")
            count += 1
            if differed:
                replaced.append(rel)
        elif (src / rel).is_file():
            replaced.append(rel)
            (src / rel).unlink()
            count += 1
    return count, replaced

# Top-level packages that belong to the Hermes host, not to the plugin. An
# unresolved one of these during import verification means this environment
# cannot see Hermes, which is not an incomplete install.
HOST_IMPORT_ROOTS = (
    "agent", "gateway", "hermes_cli", "tui_gateway", "hermes_constants",
)

# Marker tables are patch-specific above. The legacy FILE_MARKERS alias remains
# only for generated test fixtures and backward-compatible imports.

# What gets installed is read from the checkout, not listed here. This list used
# to be hardcoded and it drifted: notify.py and refine_trace.py joined the plugin
# and never joined the list, so a fresh install copied a tree whose core.py
# raised ModuleNotFoundError on import -- a plugin that could not load at all,
# while the installer printed SUCCESS. The asymmetry decides the rule: an extra
# file costs a few KB, a missing one costs the whole plugin.
PLUGIN_MANIFEST_EXTRAS = ("plugin.yaml",)

# core.py imports every one of these at module level, so the absence of any one
# of them is a dead install. Derivation should cover them already; this is the
# guard for derivation itself going wrong.
#
# desktop/plugin.js is deliberately not here. Nothing in the plugin imports it and
# the host only reads it when the desktop app runs, so its absence costs the
# status-bar item and the [Update] / [Fix] buttons, not the plugin -- a wrong
# thing to refuse an install over. `test_an_install_ships_the_desktop_half` is
# what keeps derivation honest about it.
REQUIRED_PLUGIN_MODULES = (
    "__init__.py", "config.py", "core.py", "journal.py", "ledger.py", "llm.py",
    "notices.py", "notify.py", "patterns.py", "refine_trace.py",
    "sanitization.py", "update_check.py", "plugin.yaml",
)


def _is_shipped(p: Path) -> bool:
    """True for a repo file that belongs in an install.

    Skips scratch and probe files (a leading underscore) while keeping dunders,
    so ``__init__.py`` ships and ``_probe_whatever.py`` does not.
    """
    return p.is_file() and (not p.name.startswith("_") or p.name.startswith("__"))


# Kept in the repository, never installed. The frozen grader of the lesson-effect
# experiment is research, not plugin code: nothing in the plugin imports it. The
# test suite runs from a checkout, and at 1.4 MB it was the largest thing in
# every install.
NOT_INSTALLED = ("lesson_effect_checker.py",)


def plugin_files() -> list[str]:
    """Every file to copy into the installed plugin, derived from the checkout."""
    rels = [
        p.name for p in sorted(PLUGIN_DIR.glob("*.py"))
        if _is_shipped(p) and p.name not in NOT_INSTALLED
    ]
    rels += [n for n in PLUGIN_MANIFEST_EXTRAS if (PLUGIN_DIR / n).is_file()]
    # The desktop half: Hermes desktop loads <plugin>/desktop/plugin.js from the
    # installed plugin, so it must travel with the install to show [Update] / [Fix].
    rels += [f"desktop/{p.name}" for p in sorted((PLUGIN_DIR / "desktop").glob("*.js"))]
    # The route patches travel with install.py, because install.py travels with
    # the plugin. The SUCCESS banner tells the operator to run
    # `python install.py --rollback` from the installed tree, and a re-install or
    # --patch-only from there needs the patches. Without them patch_candidates()
    # is empty and the installer refuses its own host with "none bundled" --
    # measured on a real clean install, where the shipped suite also failed for
    # the same reason. A few KB against an installer that cannot install.
    rels += [f"assets/{p.name}" for p in sorted(PATCH_DIR.glob(PATCH_GLOB))]
    return rels


def hermes_home_dir(src: Path | None = None) -> Path:
    """The Hermes data directory, resolved the way the plugin itself resolves it.

    Installing into a different directory than the one the plugin reads is the
    defect that made this plugin inert on Windows: Hermes stores its data in
    %LOCALAPPDATA%\\hermes, and an installer that hardcodes ~/.hermes copies the
    files somewhere nothing ever looks -- silently, exit 0. So an explicit
    HERMES_HOME wins (a user pointing somewhere is not to be second-guessed) and
    everything else goes through config.hermes_home(), the one place this project
    resolves Hermes paths.

    ``src`` is the Hermes checkout, and it goes on sys.path for the duration:
    config.hermes_home() asks the HOST helper ``hermes_constants`` first, and
    without the checkout importable that branch is unreachable from a standalone
    ``python install.py`` -- so the installer would silently use the generic
    fallback while the gateway used the host's answer. That is the same divergence
    in a new place. verify_plugin_imports already puts ``src`` on the subprocess
    PYTHONPATH for this reason.
    """
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    added = [str(p) for p in (src,) if p is not None]
    sys.path[:0] = added
    # Importing the host helper out of the checkout writes
    # <checkout>/__pycache__/hermes_constants.*.pyc otherwise -- measured on a real
    # 8.31 worktree. Reading the host's answer must not modify the host.
    dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "_refine_install_config", PLUGIN_DIR / "config.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return Path(module.hermes_home())
    except Exception:
        # config.py ships beside this file, so reaching here means the plugin
        # tree is broken; resolve the way config would have without the host.
        if os.name == "nt":
            local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
            if local_app_data:
                return Path(local_app_data) / "hermes"
        return Path(os.path.expanduser("~/.hermes"))
    finally:
        sys.dont_write_bytecode = dont_write
        for entry in added:
            if entry in sys.path:
                sys.path.remove(entry)


def _emit(stream, text: str) -> None:
    """Print what the console can render; never raise on the console's encoding.

    These messages carry '->' as U+2192 and '...' as U+2026. A legacy Windows
    console is cp1251/cp866 and can encode neither, so a plain print raises
    UnicodeEncodeError -- and the arrow line sits between copying the plugin
    files and writing the metadata, so that crash leaves a copied plugin with no
    metadata, after which --rollback reports "No rollback metadata found" and the
    copy stays behind. Degrade the text, never the install.
    """
    try:
        print(text, file=stream, flush=True)
        return
    except UnicodeEncodeError:
        pass
    enc = getattr(stream, "encoding", None) or "ascii"
    try:
        degraded = text.encode(enc, "replace").decode(enc, "replace")
    except (LookupError, UnicodeError):
        # A stream can name a codec Python does not have, or over-report what it
        # can encode. ASCII is the floor every console renders.
        degraded = text.encode("ascii", "replace").decode("ascii")
    try:
        print(degraded, file=stream, flush=True)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode("ascii"), file=stream, flush=True)


def say(msg: str) -> None:
    _emit(sys.stdout, msg)


def fail(msg: str, code: int = 1) -> None:
    _emit(sys.stderr, f"ERROR: {msg}")
    sys.exit(code)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        timeout=60, encoding="utf-8", errors="replace",
    )


def systemd_unit_dirs() -> tuple[Path, ...]:
    """Where a gateway unit file may live.

    A function rather than a module constant: the user-unit path derives from
    Path.home(), which must be read when the search runs, not when this module
    is imported. It is also the seam tests replace -- on a real Hermes host the
    running gateway's unit names a real checkout, which would otherwise win over
    any fixture a test builds.
    """
    return (
        Path("/etc/systemd/system"),
        Path.home() / ".config/systemd/user",
    )


def _is_checkout(path: Path) -> bool:
    """True when `path` is a Hermes checkout this user can read.

    Path.is_file() raises PermissionError under a home this user cannot enter
    (a gateway run by another user names one); that is "not a candidate", not
    a reason to stop looking.
    """
    try:
        return (path / "hermes_cli" / "plugins.py").is_file()
    except OSError:
        return False


def find_hermes_src(explicit: str | None) -> Path:
    """Locate the active Hermes checkout without POSIX-only tools.

    An explicit --hermes-src is taken as given or refused; it never falls
    through to another Hermes. Scripts point it at scratch clones, and a
    clone whose checkout failed must not turn into the user's live install.
    """
    if explicit:
        chosen = Path(explicit).resolve()
        if _is_checkout(chosen):
            return chosen
        fail(f"--hermes-src {explicit} is not a Hermes checkout (no hermes_cli/plugins.py).")
    candidates: list[Path] = []
    env = os.environ.get("HERMES_SRC")
    if env:
        candidates.append(Path(env))
    # systemd ExecStart of the user's gateway service, parsed portably
    for unit_dir in systemd_unit_dirs():
        unit = unit_dir / "hermes-gateway.service"
        # Drop-ins are where a host switches release: the base unit keeps naming
        # the retired tree while `<unit>.d/zz-*.conf` resets ExecStart and names
        # the live one. Reading only the base file reports the checkout nobody is
        # running -- and --patch-only would then patch it, leaving the real
        # Hermes unpatched while --status called it `patched`.
        sources = [unit] + sorted((unit_dir / "hermes-gateway.service.d").glob("*.conf"))
        text = ""
        for source in sources:
            try:
                text += source.read_text(encoding="utf-8", errors="replace") + "\n"
            except OSError:
                continue
        if not text.strip():
            continue
        # Last ExecStart= wins, across the base unit and its drop-ins in order.
        # A bare `ExecStart=` is systemd's reset directive and names no binary;
        # skip it rather than index into an empty split.
        for line in reversed(text.splitlines()):
            s = line.strip()
            if not s.startswith("ExecStart="):
                continue
            rhs = s.split("=", 1)[1].split()
            if not rhs:
                # A bare `ExecStart=` is systemd's reset directive and names no binary.
                continue
            first = rhs[0].lstrip("-@+:!")   # ExecStart=-/+/@/!/: prefixes attach to path
            if not first:
                continue
            # .../venv/bin/python|hermes -> walk up to the checkout root
            p = Path(first)
            for parent in p.parents:
                if _is_checkout(parent):
                    candidates.append(parent)
                    break
            break
    # Desktop layout: a `git` install puts the checkout INSIDE the Hermes data
    # directory (%LOCALAPPDATA%\hermes\hermes-agent on Windows), which is not
    # reachable by the by-name scan of ~ below -- "AppData" does not contain
    # "hermes". Measured on a stock Windows 0.21.0 install: every candidate above
    # missed it and --status refused with "Cannot locate an active Hermes
    # checkout" until --hermes-src was passed by hand. Resolve it through the one
    # place this project resolves Hermes paths, never from Path.home().
    try:
        data_home = hermes_home_dir()
    except Exception:
        data_home = None
    if data_home is not None:
        candidates.append(data_home / "hermes-agent")
        try:
            entries = sorted(data_home.iterdir())
        except OSError:
            entries = []
        candidates.extend(e for e in entries if "hermes" in e.name.lower())

    # Common locations
    home = Path.home()
    for base in (home / "releases", home):
        if base.is_dir():
            try:
                entries = sorted(base.iterdir())
            except OSError:
                continue
            for e in entries:
                if "hermes" in e.name.lower() and _is_checkout(e):
                    candidates.append(e)
    for c in candidates:
        c = c.resolve()
        if _is_checkout(c):
            return c
    fail(
        "Cannot locate an active Hermes checkout. Set HERMES_SRC=/path/to/hermes-agent "
        "or pass --hermes-src."
    )


def git_head_short(repo: Path) -> str | None:
    r = run_git(repo, "rev-parse", "--short=10", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def applied_patch_files(src: Path, patch: Path | None = None) -> list[str]:
    """Targets carrying the markers for one patch topology.

    When ``patch`` is omitted, return the strongest detected topology. A complete
    topology always wins over a partial one; otherwise the topology with the most
    markers is the most useful diagnosis.
    """
    if patch is not None:
        markers = patch_markers(patch)
        return [
            rel for rel, marker in markers.items()
            if (src / rel).is_file()
            and marker in (src / rel).read_text(encoding="utf-8", errors="replace")
        ]
    _patch, applied, _total = detected_patch_topology(src)
    return applied


def detected_patch_topology(src: Path) -> tuple[Path | None, list[str], int]:
    """Return the best matching patch, marked targets, and that topology's size."""
    states: list[tuple[Path, list[str], int]] = []
    candidates = patch_candidates()
    if not candidates:
        candidates = [PATCH_DIR / "invocation-route-v2026.8.31.patch"]
    for patch in candidates:
        markers = patch_markers(patch)
        applied = [
            rel for rel, marker in markers.items()
            if (src / rel).is_file()
            and marker in (src / rel).read_text(encoding="utf-8", errors="replace")
        ]
        states.append((patch, applied, len(markers)))
    complete = next((state for state in states if len(state[1]) == state[2]), None)
    if complete is not None:
        return complete
    return max(states, key=lambda state: len(state[1]))


def classify_host(src: Path) -> tuple[str, str]:
    """Return (state_class, detail). States: stock, patched, outdated, partial, dirty, incompatible.

    ``outdated`` is a host whose markers are all present but whose patched files
    no bundled patch reverses out of: it carries an earlier revision of a patch
    that has since been fixed. Markers alone cannot tell the two apart, so without
    this state a corrected patch could never reach a host that had the old one.

    Each bundled patch owns its topology. A host is patched when any one topology
    is complete, partial when the strongest topology has some but not all markers,
    and stock when a patch applies cleanly. Dirty checks cover the union so no
    candidate can overwrite user work.
    """
    head = git_head_short(src)
    if head is None:
        return ("incompatible", "not a git checkout; refusing to patch blind")

    detected, applied, total = detected_patch_topology(src)
    if total and len(applied) == total:
        applied_revision = select_reverse_patch(src)
        if applied_revision is None:
            return (
                "outdated",
                f"all {total} files carry {detected.name if detected else 'route'} markers "
                f"at {head}, but no bundled patch revision reverses out of them: the "
                "applied revision has been superseded",
            )
        # Name the revision that is actually on the host. Patches of one family share
        # a marker table, so the marker scan alone names the newest of them.
        return (
            "patched",
            f"all {total} files carry {applied_revision.name} markers at {head}",
        )
    if applied:
        return (
            "partial",
            f"{len(applied)}/{total} files carry {detected.name if detected else 'route'} "
            f"markers at {head}",
        )

    targets = all_patch_target_files()
    st = run_git(src, "status", "--short", "--", *targets)
    if st.returncode == 0 and st.stdout.strip():
        touched = [line.split()[-1] for line in st.stdout.splitlines()]
        return ("dirty", f"user-modified patch targets before install: {touched}")

    chosen = select_patch(src)
    if chosen is not None:
        return ("stock", f"clean base {head}; {chosen.name} applies")
    tried = [p.name for p in patch_candidates()] or ["none bundled"]
    return (
        "incompatible",
        f"no bundled route patch applies to base {head}; tried: {tried}. "
        "The patch needs rebasing onto this host's version.",
    )


def backup_host(src: Path, meta_dir: Path) -> Path:
    """Back up the union of every bundled patch topology before host mutation."""
    meta_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = meta_dir / f"host-backup-{stamp}.zip"
    counter = 1
    while backup_path.exists():
        backup_path = meta_dir / f"host-backup-{stamp}-{counter}.zip"
        counter += 1
    with zipfile.ZipFile(backup_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for rel in all_patch_target_files():
            target = src / rel
            if target.is_file():
                z.write(target, arcname=rel)
    return backup_path


def ensure_patch_transaction(meta: dict, patch: Path | None) -> None:
    """Refuse to bind an existing rollback backup to a different topology."""
    if patch is None:
        return
    host = meta.get("host") or {}
    backup = host.get("backup")
    if not backup or not Path(backup).is_file():
        return
    recorded_name = host.get("patch")
    recorded_markers = patch_markers(Path(recorded_name)) if recorded_name else FILE_MARKERS
    if recorded_markers == patch_markers(patch):
        return
    fail(
        f"rollback metadata belongs to {recorded_name or 'a legacy patch'}, but "
        f"{patch.name} uses a different host topology. Run --rollback against "
        "the recorded install (or archive its metadata) before patching this host."
    )


def record_host_backup(
    src: Path, meta_dir: Path, meta: dict, patch: Path | None = None,
) -> None:
    """Back up the patch targets and persist the pointer BEFORE mutating the host.

    Every failure between a host mutation and the end of the run used to leave a
    host nothing could undo: the zip was on disk, no metadata referenced it, and
    --rollback answered "No rollback metadata found; nothing to roll back". Both
    mutating paths -- the reverse of a partial host and the patch apply itself --
    now record first, so the fail() that follows is recoverable. Measured before
    this: a partial host whose apply failed marker verification lost the user's
    three patched files, wrote two orphan zips, and denied anything had happened.
    """
    previous = dict(meta.get("host") or {})
    fresh = str(backup_host(src, meta_dir))
    # Computed before the mutation: afterwards they exist. Unioned with what an
    # earlier run recorded, or a second run would drop the file the first one
    # created and rollback would leave it on the host.
    created = set(previous.get("created_files") or [])
    patch_content = patch_content_files(patch) if patch else ALL_PATCH_CONTENT
    created |= {rel for rel in patch_content if not (src / rel).is_file()}

    keep = previous.get("backup") if previous.get("backup") and Path(previous["backup"]).is_file() else None
    host = {
        # The FIRST backup stays the restore target: it holds the state the user
        # actually had before any of our runs. A later run's zip holds whatever
        # this installer had already done to the host, and restoring that would
        # reinstate an intermediate state while claiming a faithful undo.
        "backup": keep or fresh,
        "created_files": sorted(created),
        "patch": previous.get("patch") or (patch.name if patch else None),
        # Stamped when the backup is taken, not refreshed per run: the top-level
        # base_head moves with every invocation, so a --plugin-only run on an
        # upgraded host used to make an old backup look current and silence the
        # moved-on warning entirely.
        "base_head": previous.get("base_head") or git_head_short(src),
    }
    if keep and fresh != keep:
        host["extra_backups"] = sorted((previous.get("extra_backups") or []) + [fresh])
    meta["host"] = host
    write_metadata(meta_dir, meta)


def check_patch_applies(src: Path, patch: Path) -> None:
    """Refuse a patch that cannot apply, before anything is written anywhere.

    `git apply --check` mutates nothing, so it belongs ahead of the backup: a run
    that is going to refuse should not leave a zip and a metadata document behind
    for a host it never touched. Measured on a real 8.31 tree, where an untracked
    leftover made the patch unappliable and the run still wrote both.
    """
    r = run_git(src, "apply", "--check", str(patch))
    if r.returncode != 0:
        fail(f"patch does not apply cleanly; aborting without changes.\n{r.stderr}")


def apply_patch(src: Path, meta_dir: Path, patch: Path) -> None:
    """Apply the chosen route patch, having already recorded a way back.

    git is already required (we classified via HEAD); `git apply` is used on
    every platform the host itself supports. Files are written through temp +
    rename by git, keeping the mutation atomic per file. The caller must have
    called record_host_backup first -- every fail() below leaves host files
    changed, and the recorded backup is what makes them recoverable.

    ``patch`` is threaded in rather than read from a module global: the
    applicable patch is chosen per host (select_patch), and --check, the apply,
    and this function's own failure-reversal must all use the SAME one. A stale
    global here reversed a different patch than it applied.
    """
    check_patch_applies(src, patch)
    r = run_git(src, "apply", str(patch))
    if r.returncode != 0:
        fail(
            "patch application failed mid-way; the host may be half-patched. "
            f"Restore it with `python install.py --rollback` (backup recorded in "
            f"{meta_dir / METADATA_NAME}).\n{r.stderr}"
        )
    expected_files = patch_files(patch)
    missing = [rel for rel in expected_files if rel not in applied_patch_files(src, patch)]
    if missing:
        rb = run_git(src, "apply", "-R", str(patch))
        left = applied_patch_files(src, patch)
        # Read the markers back rather than reporting git's exit code as if it
        # were the outcome: "patch reversed rc=0" was a claim about the host that
        # nothing had checked.
        fail(
            f"verification failed ({missing}); attempted reverse rc={rb.returncode}, "
            f"{len(left)}/{len(expected_files)} files still carry the marker. "
            f"`python install.py --rollback` restores the recorded backup."
        )


def compile_all(src: Path, patch: Path | None = None) -> None:
    """Byte-compile the selected patch targets without writing into the host."""
    import py_compile

    with tempfile.TemporaryDirectory(prefix="refine-compile-") as td:
        for index, rel in enumerate(patch_content_files(patch)):
            py_compile.compile(
                str(src / rel), cfile=str(Path(td) / f"{index}.pyc"), doraise=True
            )


def capability_script(src: Path, dest: Path) -> str:
    """The synthetic route smoke the installer runs in a fresh interpreter.

    ``hermes_bootstrap`` comes first, as in Hermes's own launchers: a Hermes that
    runs on its bundled Python re-executes into it, and only the bootstrap puts the
    venv's packages (ruamel.yaml and the rest) on the path. Without it the probe
    failed on Hermes main 2026-10 with "No module named 'ruamel'" although the
    install was fine. An older Hermes has no such module; the import is skipped.
    The plugin directory goes on the path after it: the bootstrap moves the Hermes
    root to the front, and a Hermes module named like a plugin one must not win.
    """
    return (
        "import sys; sys.path.insert(0, r'%s')\n"
        "try:\n"
        "    import hermes_bootstrap  # noqa: F401\n"
        "except ImportError:\n"
        "    pass\n"
        "sys.path.insert(0, r'%s')\n" % (str(src), str(dest))
    ) + r'''
import json
from types import SimpleNamespace
from agent.plugin_llm import PluginInvocationRoute, PluginLlm
import llm as refine_llm

class RecordingClient:
    def __init__(self):
        self.calls = []
        outer = self
        class Completions:
            def create(self, **kwargs):
                outer.calls.append(kwargs)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                        "action": "no_op", "kind": "memory",
                        "reason": "synthetic route smoke"
                    })))],
                    usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                    model="refine-smoke-model",
                )
        self.chat = SimpleNamespace(completions=Completions())

client = RecordingClient()
route = PluginInvocationRoute(
    provider="custom", model="refine-smoke-model",
    base_url="https://synthetic.invalid/v1", api_key="synthetic",
    api_mode="chat_completions", client=client,
).validated()
facade = PluginLlm(plugin_id="refine").bind_invocation(route)
proposal = refine_llm.propose(facade, "synthetic evidence only", [], [])
assert proposal.get("action") == "no_op", proposal
assert not proposal.get("failure"), proposal
assert len(client.calls) == 1, f"expected one physical request, got {len(client.calls)}"
print("CAPABILITY_OK")
'''


def python_of(src: Path) -> str:
    """Pick the interpreter that runs this Hermes checkout."""
    for cand in (
        src / ".venv" / "bin" / "python",
        src / ".venv" / "Scripts" / "python.exe",
        src / ".venv" / "Scripts" / "python",
    ):
        if cand.is_file():
            return str(cand)
    return sys.executable


def plugin_dest_for(src: Path | None = None) -> Path:
    """Where the plugin goes. Known before any copying, so it can be recorded first."""
    return hermes_home_dir(src) / "plugins" / "refine"


def remove_recorded_plugin_files(dest: Path, recorded) -> tuple[list[str], list[str]]:
    """Delete only the files install_plugin recorded copying. Returns (removed, kept).

    An rmtree of ``dest`` is not a rollback of this installer's work, because
    ``dest`` is not exclusively this installer's. ``plugin_dest_for()`` returns
    ``<hermes home>/plugins/refine`` and ``config.legacy_journal_dir()`` returns
    the identical path, so on a host whose runtime data has not migrated, the
    destination also holds ``refine_journal.jsonl``, ``backups/`` and
    ``skill_stats.json``. Removing those deletes the pre-edit backups Invariant 5
    guarantees and the journal that names them -- refine destroying the record of
    its own edits while printing "Plugin removed" and exiting 0. Whatever else the
    operator keeps there goes too.

    ``meta["plugin_files"]`` is written by install_plugin for exactly this, so
    nothing has to be guessed. Only paths inside ``dest`` are touched: a record
    carried forward from a run under a different HERMES_HOME names files this
    rollback is not removing, and deleting outside the destination it just
    reported is not a thing a rollback should do quietly.
    """
    removed: list[str] = []
    kept: list[str] = []

    def _key(path: Path) -> str:
        # normpath BEFORE normcase: normcase only folds case and separators, so a
        # raw prefix test let ``<dest>/../../..`` through -- it starts with dest
        # as a string while resolving somewhere else entirely. Measured: an entry
        # of that shape deleted a MEMORY.md three levels above the destination.
        # normpath, not resolve(), because resolve() follows symlinks and a
        # symlinked plugin directory would then fail its own containment test.
        return os.path.normcase(os.path.normpath(str(path)))

    dest_key = _key(dest)
    parents: set[Path] = set()
    for entry in recorded or []:
        target = Path(str(entry))
        key = _key(target)
        if key != dest_key and not key.startswith(dest_key + os.sep):
            kept.append(str(target))
            continue
        try:
            if target.is_file() or target.is_symlink():
                target.unlink()
                removed.append(str(target))
                parents.add(target.parent)
            elif not target.exists():
                # Already gone: not ours to remove and not a leftover either, so
                # it belongs in neither list. Counting it as removed was harmless;
                # counting a leftover as removed is not, see below.
                parents.add(target.parent)
            else:
                # A directory, or something that is neither a file nor a symlink.
                # It is still on disk, and "no OSError was raised" is not "the
                # path is gone": reporting it as removed leaves ``kept`` empty,
                # which do_rollback reads as "everything the installer created is
                # gone" before deleting the metadata that names this leftover.
                kept.append(str(target))
        except OSError:
            # Windows with a running gateway holding the module open is the usual
            # cause. A file left behind must keep the record that finds it.
            kept.append(str(target))
    # Deepest first, so a directory only becomes prunable after its children are.
    for parent in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        current = parent
        while True:
            ckey = _key(current)
            if ckey != dest_key and not ckey.startswith(dest_key + os.sep):
                break
            try:
                current.rmdir()
            except OSError:
                break  # not empty, or in use: leave it and everything above it
            current = current.parent
    return removed, kept


def install_plugin(meta: dict, src: Path | None = None) -> str:
    """Copy plugin files into <hermes home>/plugins/refine (idempotent)."""
    dest = plugin_dest_for(src)
    files = plugin_files()
    absent = [m for m in REQUIRED_PLUGIN_MODULES if m not in files]
    if absent:
        fail(
            f"refusing to install an incomplete plugin: {absent} not found in "
            f"{PLUGIN_DIR}. Installing without them yields a plugin that cannot "
            "be imported at all."
        )
    previous = list(meta.get("plugin_files") or [])
    copied = []
    for rel in files:
        s = PLUGIN_DIR / rel
        d = dest / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        if s == d:
            continue
        shutil.copy2(s, d)
        copied.append(str(d))
    remove_files_no_longer_shipped(dest, previous, copied)
    meta["plugin_dest"] = str(dest)
    meta["plugin_files"] = copied
    return str(dest)


def remove_files_no_longer_shipped(dest: Path, previous: list, current: list) -> None:
    """Delete what an earlier install copied and this one no longer ships.

    An update copies over the old tree, so a file dropped from the install stays
    in every existing one unless something removes it. Only paths the earlier
    install recorded, and only inside ``dest``; a directory left holding nothing
    but a ``__pycache__`` goes with it.
    """
    root = dest.resolve()
    keep = {str(Path(p).resolve()) for p in current}
    emptied = set()
    for value in previous:
        path = Path(value)
        try:
            resolved = path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if str(resolved) in keep or not resolved.is_file():
            continue
        resolved.unlink()
        emptied.add(resolved.parent)
    for directory in sorted(emptied, key=lambda d: len(d.parts), reverse=True):
        if directory == root or not directory.is_dir():
            continue
        leftovers = [child for child in directory.iterdir() if child.name != "__pycache__"]
        if not leftovers:
            shutil.rmtree(directory, ignore_errors=True)


def verify_plugin_imports(dest: Path, python: str, src: Path) -> str:
    """Import the tree that was just copied, using the interpreter that will load it.

    The pre-existing capability verification checks the HOST patch markers and
    never touches the copied plugin, which is exactly how an install missing
    notify.py could print SUCCESS while the plugin was unloadable. ``core``
    imports every sibling module at module level, so one import exercises the
    whole copy.

    A missing PLUGIN module is fatal, and so is a copy that does not parse:
    neither can come from anywhere but the copied tree, and both mean the plugin
    cannot load anywhere. A missing HOST module (``agent.*``, ``gateway.*``) is
    not fatal -- it means this environment cannot resolve Hermes the way the
    gateway does, not that the install is incomplete, and failing on it would
    refuse a good install. That distinction is why --plugin-only on an unpatched
    host still succeeds: an unpatched host genuinely cannot satisfy the import.

    What is not allowed is claiming to know which of the two it was. Anything
    that is neither a known plugin-module absence nor an identifiable host
    resolution failure is now reported as unclassified and NOT verified. The
    previous wording asserted "this is host resolution in this environment" for
    every failure it did not recognise -- including a syntax error in core.py,
    which it waved through with exit 0.
    """
    owned = sorted(
        Path(rel).stem for rel in plugin_files()
        if rel.endswith(".py") and "/" not in rel
    )
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join([str(src)] + ([existing] if existing else []))
    # Importing host modules from the checkout writes agent/__pycache__/*.pyc into
    # it. Small, but --plugin-only promises not to write into the host tree, and a
    # promise with an asterisk is not one. Measured: the pyc appeared next to the
    # host sources on every plugin-only run.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    r = subprocess.run(
        [python, "-c", "import core"],
        cwd=str(dest), capture_output=True, text=True, timeout=120,
        encoding="utf-8", errors="replace", env=env,
    )
    if r.returncode == 0:
        say("Plugin import verified in a fresh interpreter.")
        return "verified"
    stderr = r.stderr or ""
    tail = [line for line in stderr.strip().splitlines() if line.strip()]
    detail = tail[-1] if tail else "no stderr"
    def _unresolved(name: str) -> bool:
        # "No module named 'gateway'" and "No module named 'gateway.run'" are the
        # same finding; matching only the first form missed every submodule.
        return (
            f"No module named '{name}'" in stderr
            or f"No module named '{name}." in stderr
        )

    # Present on disk means the absence is not about our copy. The Hermes
    # checkout is on this subprocess's PYTHONPATH, so host code runs during
    # verification and a generic name it fails to import (``config`` is both a
    # plugin module and a common host one) must not be read as a broken copy.
    absent = [
        name for name in owned
        if _unresolved(name) and not (dest / f"{name}.py").is_file()
    ]
    if absent:
        fail(
            f"the installed plugin is missing its own module(s) {absent}; the copy "
            f"is incomplete and the plugin cannot load.\n  {detail}\n  tree: {dest}"
        )
    if "SyntaxError" in stderr or "IndentationError" in stderr:
        fail(
            "the installed plugin does not parse; the copy cannot load in any "
            f"environment.\n  {detail}\n  tree: {dest}"
        )
    # A missing symbol on an older or unpatched host is an identifiable host
    # mismatch too. Match the actual exception, not source lines or an unrelated
    # RuntimeError that merely mentions a host import.
    missing_symbol = re.fullmatch(
        r"ImportError: cannot import name '[^']+' from '([^']+)'(?: \([^\n]*\))?",
        detail,
    )
    host_absent = [
        name for name in HOST_IMPORT_ROOTS
        if _unresolved(name) or (
            missing_symbol and (
                missing_symbol.group(1) == name
                or missing_symbol.group(1).startswith(name + ".")
            )
        )
    ]
    if host_absent:
        say(
            f"NOTE: could not fully import the plugin here ({detail}). The "
            f"unresolved name is a Hermes host module {host_absent}, so this is "
            "host resolution in this environment, not an incomplete install."
        )
        return "host-unresolved"
    say(
        f"NOTE: the plugin copy could NOT be imported here and the failure was not "
        f"classified ({detail}). No plugin module is missing and the copy parses, "
        "so it may still be fine -- but this run did not verify it. Check the tree "
        f"before relying on it: {dest}"
    )
    return "unclassified"


# ---------------------------------------------------------------------------
# Memory budget. Refine's whole purpose is writing lessons into the Hermes memory
# store, and the stock budget was sized for weaker models: 2200 characters, about
# 800 tokens. Measured on a real install, six applied edits filled a third of it
# in a day. A plugin that fills the store it depends on is not usable at the stock
# budget, so the install raises it.
#
# TWO files, because neither one alone reaches everybody. Hermes writes the key
# out into config.yaml from config_defaults, so an existing user's file already
# contains it and the code default is never consulted -- only the file matters. A
# user who installs the plugin before Hermes has ever generated a config has no
# file, so only the default matters. Doing one and not the other leaves half of
# all users at 2200.
#
# The rule is a FLOOR: anything below it comes up to it, anything at or above it is
# the operator's own number and is left exactly as it is. So a stock 2200 and a
# hand-set 3000 both become 4400, while 20000 stays 20000. One rule, three
# properties: a bigger budget is never reduced, the operation is idempotent, and
# nobody's deliberate choice is overwritten.
MEMORY_LIMIT_STOCK_DEFAULT = 2200
MEMORY_LIMIT_FLOOR = 4400
CONFIG_DEFAULTS_REL = "hermes_cli/config_defaults.py"

# Only the digits are replaced, so indentation, quoting and any trailing comment
# survive untouched.
_YAML_LIMIT_RE = re.compile(
    r"^(?P<lead>[ \t]*memory_char_limit[ \t]*:[ \t]*)(?P<value>\d+)",
    re.MULTILINE,
)
_DEFAULTS_LIMIT_RE = re.compile(
    r"(?P<lead>[\"']memory_char_limit[\"'][ \t]*:[ \t]*)(?P<value>\d+)"
)


def _limit_regex_for(path: Path) -> "re.Pattern[str]":
    return _YAML_LIMIT_RE if path.suffix in (".yaml", ".yml") else _DEFAULTS_LIMIT_RE


def _find_limit(path: Path) -> tuple[str, int, str, tuple[int, int]]:
    """Locate the single memory_char_limit value in ``path``.

    Returns ``(status, value, text, span)``. An empty status means exactly one
    value was found and the other three are usable; any other status is the reason
    the file cannot be touched, and the caller prints it. Nothing here raises: a
    silent skip on a user's live config is indistinguishable from success.

    Read with ``newline=""`` so the caller can write the file back verbatim.
    Without it, editing an LF config on Windows rewrites every line to CRLF and
    the diff the user sees is their whole config instead of one number.

    ``errors="surrogateescape"`` and not ``"replace"``, because the text read here
    is written back: config.yaml is the user's live file, holds their provider,
    model and keys, and by design has no backup. ``"replace"`` turns every byte
    that is not valid UTF-8 into U+FFFD, and _write_limit then persists those
    replacement characters over the user's actual bytes -- a permanent,
    unrecoverable edit to content this installer was never asked to touch, for a
    run whose only job is one number. Windows Notepad before 2019 saved ANSI by
    default, so a cp1251 comment in a config is not hypothetical.
    surrogateescape round-trips those bytes instead, and _write_limit restores
    them verbatim.
    """
    if not path.is_file():
        return "absent", 0, "", (0, 0)
    with open(
        path, "r", encoding="utf-8", errors="surrogateescape", newline=""
    ) as handle:
        text = handle.read()
    matches = list(_limit_regex_for(path).finditer(text))
    if not matches:
        return "key-absent", 0, text, (0, 0)
    if len(matches) > 1:
        # Two declarations mean the effective value is not knowable from a regex,
        # and guessing which one wins is how a config gets silently broken.
        return f"ambiguous ({len(matches)} occurrences)", 0, text, (0, 0)
    match = matches[0]
    return "", int(match.group("value")), text, (match.start("value"), match.end("value"))


def _write_limit(path: Path, text: str, span: tuple[int, int], value: int) -> None:
    """Replace just the digits, so indentation, quoting and comments survive.

    Paired with _find_limit's surrogateescape: any byte that was not valid UTF-8
    is carried in ``text`` as a lone surrogate and goes back out as the original
    byte. Both halves need the handler -- writing with the default strict codec
    would raise on the surrogate and abort the raise instead.
    """
    updated = text[: span[0]] + str(value) + text[span[1] :]
    with open(
        path, "w", encoding="utf-8", errors="surrogateescape", newline=""
    ) as handle:
        handle.write(updated)


def _raise_limit(
    path: Path,
    *,
    floor: int,
    before_write: Callable[[int], None] | None = None,
) -> tuple[str, int]:
    """Bring one integer up to ``floor`` when it is below it.

    The rule is a FLOOR, not an exact match: anything under ``floor`` comes up to
    it, anything at or above it is the operator's own number and is left as it is.
    So a stock 2200 and a hand-set 3000 both become 4400, while 20000 stays 20000.
    This can therefore never lower a limit, and running it twice changes nothing.

    Returns ``(status, previous_value)``. The previous value is what rollback
    restores -- assuming everyone started at the stock default would hand a user
    who had 3000 a 2200 they never chose.

    ``before_write`` is called with the previous value at the one moment that
    matters: after this function has decided it is going to write, and before it
    writes. That is where the way back has to be recorded -- see
    raise_memory_limit. It exists as a hook rather than as a second read at the
    call site because a read-then-decide-then-record-then-write split there would
    re-read the file and could disagree with what actually gets written.
    """
    status, value, text, span = _find_limit(path)
    if status:
        return status, 0
    if value == floor:
        return f"already {floor}", value
    if value > floor:
        return f"left alone (operator set {value}, above {floor})", value
    if before_write is not None:
        before_write(value)
    _write_limit(path, text, span, floor)
    return "raised", value


def _lower_limit(path: Path, *, expect: int, restore: int) -> str:
    """Put one integer back, but only if it is still the number we wrote."""
    status, value, text, span = _find_limit(path)
    if status:
        return status
    if value != expect:
        return f"left alone (now {value}, not the {expect} this install wrote)"
    if value == restore:
        return f"already {restore}"
    _write_limit(path, text, span, restore)
    return "restored"


def raise_memory_limit(src: Path, meta: dict, *, include_host: bool) -> None:
    """Bring the memory budget up to the floor, and record how to undo it.

    Merges into any record carried forward by new_metadata instead of replacing
    it. A repeat install finds the value already at the floor and would otherwise
    record "already 4400", erasing the one note that says this install raised the
    file from 2200 -- after which rollback leaves the raise in place forever.

    Each raise is recorded AND persisted before the file is written, not after the
    whole function returns. Two targets are written in sequence and the caller
    persists once at the end, so an OSError on the second used to leave the first
    raise on disk with nothing referencing it -- exactly the window 629a177 closed
    for the host patch. Recording early over-records rather than under-records,
    which is the safe direction: _lower_limit refuses to touch a value that is not
    the one we wrote, so a record for a write that never landed declines instead of
    clobbering.
    """
    meta_dir = metadata_dir(src)
    existing = (meta.get("memory_limit") or {}).get("targets") or {}
    # Seeded from the carried-forward record, not empty. A --plugin-only rerun
    # visits only config.yaml, and rebuilding the map from just the targets THIS
    # run touched deleted the host file's entry -- the same un-rollback-able host
    # 208ab6c fixed, reached by dropping the target instead of overwriting its
    # value. A target this run does not visit keeps whatever an earlier run
    # recorded; a target it does visit is overwritten below as before.
    targets: dict[str, dict] = dict(existing)
    # Published into meta before the first write, and mutated in place afterwards,
    # so what the pre-write persist below puts on disk is this same record.
    meta["memory_limit"] = {"floor": MEMORY_LIMIT_FLOOR, "targets": targets}
    raised_here: list[str] = []

    def apply_to(path: Path, label: str) -> str:
        prior = existing.get(str(path))
        keep_prior = isinstance(prior, dict) and prior.get("status") == "raised"

        def record_before_writing(previous: int) -> None:
            # The only moment this can be done safely: the decision to write is
            # made, the write has not happened. If the write then fails, we have
            # over-recorded, and _lower_limit declines a value it did not write.
            targets[str(path)] = {"status": "raised", "previous": previous}
            write_metadata(meta_dir, meta)

        status, previous = _raise_limit(
            path,
            floor=MEMORY_LIMIT_FLOOR,
            # An earlier install's record already names the original number and is
            # already on disk, so there is nothing to record before this write.
            before_write=None if keep_prior else record_before_writing,
        )
        if status == "raised":
            raised_here.append(str(path))
        if keep_prior:
            # An earlier run of this installer did the raise. That record is the
            # only thing that knows the original number, so it wins and this
            # run's "already 4400" is not allowed to overwrite it.
            targets[str(path)] = prior
            say(f"  {label}: {status} (raise recorded by an earlier install)")
            return status
        targets[str(path)] = {"status": status, "previous": previous}
        say(f"  {label}: {status}")
        return status

    apply_to(hermes_home_dir(src) / "config.yaml", str(hermes_home_dir(src) / "config.yaml"))
    if include_host:
        apply_to(src / CONFIG_DEFAULTS_REL, CONFIG_DEFAULTS_REL)
    else:
        # Said out loud: --plugin-only promises no writes into the host checkout,
        # and a silently skipped half leaves a future reader wondering why a
        # config generated later is still below the floor.
        say(
            f"  {CONFIG_DEFAULTS_REL}: skipped (--plugin-only writes nothing into "
            "the host checkout; a config generated later will still say "
            f"{MEMORY_LIMIT_STOCK_DEFAULT})"
        )
    # What THIS run raised, not what the record contains: the record is seeded from
    # earlier runs, so reading the message off it would announce a raise on a rerun
    # that changed nothing.
    if raised_here:
        # update_check._MEMORY_RAISED reads this line as "a fix raised the budget".
        say(
            f"Memory budget raised to {MEMORY_LIMIT_FLOOR} chars. Takes effect on "
            "the next gateway restart."
        )


def restore_memory_limit(meta: dict) -> None:
    """Undo the raise by putting each file's own previous number back.

    Deliberately NOT a file restore. config.yaml is a live file the user edits;
    putting a pre-install copy back would silently destroy every unrelated change
    made since. Reversing one integer cannot.

    Each target restores the value IT had, not a global default: a user who ran the
    install at 3000 gets 3000 back. And a value that is no longer the one this
    install wrote is left alone -- they changed it afterwards, and their number
    outranks our undo.
    """
    record = meta.get("memory_limit") or {}
    targets = record.get("targets") or {}
    floor = record.get("floor")
    if not isinstance(floor, int):
        return
    for path_str, entry in sorted(targets.items()):
        if not isinstance(entry, dict) or entry.get("status") != "raised":
            # We did not change this file, so rollback does not touch it.
            continue
        previous = entry.get("previous")
        if not isinstance(previous, int) or previous <= 0:
            say(f"  memory limit {path_str}: no previous value recorded; left alone")
            continue
        status = _lower_limit(Path(path_str), expect=floor, restore=previous)
        say(f"  memory limit {path_str}: {status}")


def write_metadata(meta_dir: Path, meta: dict) -> Path:
    meta_dir.mkdir(parents=True, exist_ok=True)
    path = meta_dir / METADATA_NAME
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_metadata(meta_dir: Path) -> dict | None:
    path = meta_dir / METADATA_NAME
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def metadata_dir(src: Path) -> Path:
    return src / ".refine-install"


def metadata_or_refuse(meta_dir: Path, *, purpose: str) -> dict | None:
    """Parsed metadata, or a refusal when the file exists and does not parse.

    load_metadata() returns None both for "no install yet" and for "the file is
    corrupt", and every caller used to treat the two the same. Both directions of
    that conflation lose the host: an install writes a fresh document over the
    corrupt one, stranding the backup zip it was the only pointer to, and a
    rollback reports "nothing to roll back" on a host that is still patched.
    Refuse, name the backups that are sitting there, and change nothing.
    """
    path = meta_dir / METADATA_NAME
    meta = load_metadata(meta_dir)
    if meta is None and path.is_file():
        zips = sorted(p.name for p in meta_dir.glob("host-backup-*.zip"))
        fail(
            f"{path} exists but does not parse as JSON, so {purpose} cannot proceed "
            "safely. It is the only record of the backup that restores this host "
            f"(backups present: {zips or 'none'}). Restore or move it aside "
            "deliberately -- accepting the loss of rollback -- and re-run."
        )
    return meta


def previous_metadata(meta_dir: Path) -> dict:
    """Metadata an install carries forward, refusing rather than overwriting junk."""
    return metadata_or_refuse(meta_dir, purpose="an install") or {}


def new_metadata(src: Path, previous: dict, *, mode: str) -> dict:
    """Fresh install metadata. One builder so the modes cannot drift apart.

    Everything that says how to undo the install is carried forward, not just the
    host block: a --patch-only run after a --plugin-only run used to drop
    plugin_dest, and then --rollback removed the host patch, said "no plugin
    destination in metadata", deleted the metadata, and left an installed plugin
    that nothing could remove or find again.

    ``mode`` is informational -- it records which path wrote the file so a later
    diagnosis is not guesswork. It deliberately drives no behaviour: a full
    install on an already-patched host also leaves the host block empty, so mode
    cannot be used to decide whether the host was ever ours. Only the host block
    and the markers on disk answer that.
    """
    meta = {
        "installer_version": 2,
        "installed_at": datetime.now(timezone.utc).isoformat(),
        "hermes_src": str(src),
        "base_head": git_head_short(src),
        "mode": mode,
        # Preserve the FIRST backup across repeat installs: it restores the
        # true pre-install state; later runs never mutated the host further.
        "host": previous.get("host", {}),
    }
    # Same reasoning, and it was missed once. The memory-limit record is the only
    # thing that says which number each file had BEFORE the raise. A second
    # install sees the value already at the floor, records "already 4400", and if
    # that overwrites the first record then rollback has nothing marked "raised"
    # and silently leaves the raise in place. Measured on a real clean host:
    # install, re-install, --rollback -> the route patch came out and the limit
    # stayed at 4400 with config_defaults.py left modified. raise_memory_limit()
    # merges into this rather than replacing it.
    if previous.get("memory_limit"):
        meta["memory_limit"] = previous["memory_limit"]
    # Only while the recorded tree is still there: carrying a stale destination
    # forward (HERMES_HOME changed between runs, or someone removed the tree by
    # hand) makes --rollback announce a removal of something already gone.
    if previous.get("plugin_dest") and Path(previous["plugin_dest"]).is_dir():
        meta["plugin_dest"] = previous["plugin_dest"]
        if previous.get("plugin_files"):
            meta["plugin_files"] = previous["plugin_files"]
    return meta


def do_status(args) -> None:
    src = find_hermes_src(args.hermes_src)
    state, detail = classify_host(src)
    if getattr(args, "json", False):
        # The machine-readable form /refine update decides from. One line, so a
        # caller never has to parse the prose report below.
        plugin_dest = plugin_dest_for(src)
        print(json.dumps({
            "hermes_src": str(src),
            "state": state,
            "detail": detail,
            "plugin_installed": (plugin_dest / "plugin.yaml").is_file(),
            "plugin_dest": str(plugin_dest),
        }))
        return
    say(f"Hermes checkout : {src}")
    say(f"State           : {state} — {detail}")
    mdir = metadata_dir(src)
    meta = load_metadata(mdir)
    if meta:
        say(f"Last install    : {meta.get('installed_at')} (installer {meta.get('installer_version')}, mode {meta.get('mode') or 'unknown'})")
        say(f"Backup          : {meta.get('host', {}).get('backup')}")
    elif (mdir / METADATA_NAME).is_file():
        # --status must not read as "never installed" when the record is simply
        # unreadable; that is the state where a patched host has no rollback.
        zips = sorted(p.name for p in mdir.glob("host-backup-*.zip"))
        say(f"Last install    : UNREADABLE metadata at {mdir / METADATA_NAME}")
        say(f"Backup          : not recoverable from metadata; zips present: {zips or 'none'}")
    plugin_dest = plugin_dest_for(src)
    say(f"Plugin installed: {(plugin_dest / 'plugin.yaml').is_file()} ({plugin_dest})")


def do_rollback(args) -> None:
    src = find_hermes_src(args.hermes_src)
    mdir = metadata_dir(src)
    meta = metadata_or_refuse(mdir, purpose="rollback")
    if not meta:
        fail("No rollback metadata found; nothing to roll back.")

    host = meta.get("host") or {}
    recorded_patch = patch_by_name(host.get("patch"))
    if not recorded_patch and host.get("patch"):
        # The file is gone, but its NAME still tells us its marker topology. A
        # fallback to the hardcoded default topology is harmless only when the
        # two agree; a cross-family record (e.g. an 0.21 revision) would restore
        # the wrong file set, so refuse rather than guess.
        recorded_markers = patch_markers(Path(host["patch"]))
        if recorded_markers != patch_markers(None):
            fail(
                f"recorded patch {host['patch']} no longer ships with this "
                f"installer, and this installer cannot reconstruct its host "
                f"topology. Backups present: "
                f"{sorted(p.name for p in mdir.glob('host-backup-*.zip')) or 'none'}. "
                "Re-run this installer (or `git apply -R`) from a copy that still "
                "carries that patch revision, and roll back from there."
            )
    restore_targets = patch_content_files(recorded_patch) if recorded_patch else PATCH_FILES
    backup_value = host.get("backup")
    moved_on = False
    recorded_head = current_head = None
    if backup_value:
        backup = Path(backup_value)
        if not backup.is_file():
            fail(f"Backup zip missing: {backup}")
        # The head recorded WITH the backup; the top-level base_head is refreshed
        # by every run and says nothing about when the zip was taken. Older
        # records have no host-level head, so fall back to it for them.
        recorded_head = host.get("base_head") or meta.get("base_head")
        current_head = git_head_short(src)
        moved_on = bool(recorded_head and current_head and recorded_head != current_head)
        if moved_on:
            # Restoring pre-install content over a checkout that has since moved
            # on is not a restore, it is a downgrade of eight files. Say so
            # before doing it, and do not call the result byte-for-byte after.
            say(
                f"WARNING: this backup was taken at {recorded_head} but the checkout is "
                f"now at {current_head}. Restoring it overwrites the current versions of "
                f"{len(restore_targets)} host files with pre-install content. If the host was "
                "upgraded since, `git apply -R` against the route patch is the safer undo."
            )
        with tempfile.TemporaryDirectory(prefix="refine-rollback-") as td:
            with zipfile.ZipFile(backup) as z:
                z.extractall(td)
            td_root = Path(td)
            for rel in restore_targets:
                restored = td_root / rel
                target = src / rel
                if restored.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(restored, target)
            for rel in host.get("created_files", []):
                target = src / rel
                if target.is_file():
                    target.unlink()
                    say(f"Removed installer-created file: {rel}")
    else:
        # Say only what the metadata proves: this installer applied no host
        # patch. Whether the host carries the route from somewhere else
        # (install.sh, a manual git apply) is not ours to claim or undo.
        say("No host backup in metadata; no Hermes host files were changed by this installer.")
        orphans = sorted(p.name for p in mdir.glob("host-backup-*.zip"))
        if orphans:
            say(
                f"WARNING: {orphans} exist in {mdir} but no metadata references them. "
                "Nothing was restored from them and they are left in place. Do not "
                "unpack one blindly: a zip can predate a host that has moved on, or "
                "come from a run whose patch never applied. `git apply -R` against "
                "the route patch, or `git checkout`, reverts a known-good base."
            )
        _detected, marked, total = detected_patch_topology(src)
        if marked:
            say(
                f"Note: {len(marked)}/{total} host files still carry the "
                f"route marker (recorded install mode: {meta.get('mode') or 'unknown'}). "
                "The host is left exactly as it is."
            )

    # plugin removal (diagnostic-only mode keeps files, removes tool registration)
    mode = args.plugin_mode or "remove"
    plugin_dest_value = meta.get("plugin_dest")
    plugin_dest = Path(plugin_dest_value) if plugin_dest_value else None
    keep_record = False
    def _would_delete_this_checkout(dest: Path) -> bool:
        """Is rmtree(dest) going to take this checkout with it?

        Both sides resolved and case-folded. Comparing a resolved dest against
        the raw module global was enough on Linux and wrong on Windows, where a
        path can arrive in 8.3 form (C:\\Users\\RUNNER~1\\...) and come back long:
        the guard then returned False and the rmtree went ahead. Equality covers
        the documented layout (the checkout IS the destination); containment
        covers a checkout nested under it, which rmtree removes just as
        thoroughly. Unknowable paths count as "yes": the one guard that keeps
        Refine from deleting the user's work fails closed.
        """
        def _key(path: Path) -> str:
            return os.path.normcase(str(path))

        try:
            resolved = dest.resolve()
            here = PLUGIN_DIR.resolve()
        except OSError:
            return True
        if _key(resolved) == _key(here):
            return True
        try:
            return _key(here).startswith(_key(resolved) + os.sep)
        except (TypeError, ValueError):
            return True

    if (
        mode == "remove"
        and plugin_dest is not None
        and _would_delete_this_checkout(plugin_dest)
    ):
        # The documented live layout has the git checkout AT the install
        # destination (~/.hermes/plugins/refine), which install_plugin already
        # recognises by copying nothing. Deleting it here would erase the
        # repository, .git and any uncommitted work included, while printing
        # "Plugin removed" and exiting 0. Refine may never delete the user's work.
        say(
            f"Plugin destination is this checkout ({plugin_dest}); keeping it. "
            "Rollback removes copies it made, never the source repository. Delete "
            "it yourself if that is what you want."
        )
        keep_record = True
    elif mode == "remove" and plugin_dest is not None and plugin_dest.is_dir():
        recorded_files = meta.get("plugin_files")
        if not recorded_files:
            # No record: a copy that died before publishing the list, or a record
            # from before the list existed. Fall back to the manifest of what an
            # install COPIES -- names the installer owns by construction -- rather
            # than to the directory, which it does not. A module dropped between
            # versions is missed by this and reported below; that is the cost of
            # not guessing, and it is cheaper than deleting the journal.
            recorded_files = [str(plugin_dest / rel) for rel in plugin_files()]
            say(
                f"No plugin_files recorded for {plugin_dest}; removing only the files "
                "this installer's manifest names, not the directory."
            )
        removed, kept = remove_recorded_plugin_files(plugin_dest, recorded_files)
        if kept:
            # Deleting the record here would leave files on disk that no later
            # --rollback can find.
            say(
                f"WARNING: {len(kept)} recorded plugin file(s) could not be removed "
                f"from {plugin_dest}: {kept[:5]}"
            )
            keep_record = True
        elif plugin_dest.is_dir():
            say(
                f"Plugin files removed ({len(removed)}) from {plugin_dest}; the "
                "directory holds content this installer did not create and is "
                "left in place."
            )
        else:
            say(f"Plugin removed: {plugin_dest}")
    elif plugin_dest is not None:
        say(f"Plugin kept in place ({mode}): {plugin_dest}")
        keep_record = plugin_dest.is_dir()
    else:
        say("No plugin destination in metadata; no plugin files were removed.")

    # Before the metadata is unlinked: this is the only record of which files the
    # install raised, and once it is gone the raise is no longer undoable.
    restore_memory_limit(meta)

    if keep_record:
        say(
            f"Keeping {mdir / METADATA_NAME}: plugin files are still on disk, and the "
            "record is what a later --rollback needs to find them."
        )
    else:
        (mdir / METADATA_NAME).unlink(missing_ok=True)
    if backup_value and moved_on:
        say(
            f"Rollback complete: host files restored from the backup taken at "
            f"{recorded_head}, which is NOT the state the checkout was in ({current_head})."
        )
    elif backup_value:
        say("Rollback complete: host restored byte-for-byte from backup.")
    else:
        say("Rollback complete.")


def do_install(args) -> None:
    if args.patch_only and args.plugin_only:
        fail("--patch-only and --plugin-only cannot be used together")

    src = find_hermes_src(args.hermes_src)
    if args.plugin_only:
        mdir = metadata_dir(src)
        meta: dict = new_metadata(src, previous_metadata(mdir), mode="plugin-only")
        say("--plugin-only: skipping host classification and host patching.")
        say("Installing Refine plugin…")
        # Recorded before the first copy, not after the last one: install_plugin
        # can die mid-copy (permissions, a full disk) and a tree no metadata names
        # is one --rollback cannot remove, while the gateway still tries to load
        # it. The destination is known without copying anything.
        meta["plugin_dest"] = str(plugin_dest_for(src))
        write_metadata(mdir, meta)
        dest = install_plugin(meta, src)
        say(f"Plugin files → {dest} ({len(meta.get('plugin_files') or [])} files)")
        # Again after the copy: plugin_files is only known once it has happened,
        # and verification below can fail() on a tree that does not parse.
        write_metadata(mdir, meta)
        say(f"Metadata → {mdir / METADATA_NAME}")
        verified = verify_plugin_imports(Path(dest), python_of(src), src)
        # Report the host across every patch target, not just plugins.py: a
        # partially patched host has the marker there and still cannot route,
        # and staying silent about it is the bug this flag work set out to end.
        detected, applied, total = detected_patch_topology(src)
        if total and len(applied) == total:
            say(
                f"Host capability present on all {total} targets for "
                f"{detected.name if detected else 'the detected patch'}; left untouched."
            )
        else:
            say(
                f"Host capability is incomplete ({len(applied)}/{total} patch "
                "targets carry the marker): refine_run will return "
                "llm_invocation_unavailable until --patch-only is run."
            )
        say("Memory budget:")
        raise_memory_limit(src, meta, include_host=False)
        write_metadata(mdir, meta)
        if verified == "unclassified":
            say("Done (--plugin-only), but the plugin import was NOT verified (see the NOTE above).")
        else:
            say("Done (--plugin-only).")
        return

    state, detail = classify_host(src)
    say(f"Hermes checkout : {src}")
    say(f"Host state      : {state} — {detail}")

    if args.patch_only and state == "patched":
        say("Host capability already present.")
        # The memory budget is part of what the plugin needs, and a Hermes update
        # can put its host default back to stock: a fix raises it here too.
        mdir = metadata_dir(src)
        meta = new_metadata(src, previous_metadata(mdir), mode="patch-only")
        say("Memory budget:")
        raise_memory_limit(src, meta, include_host=True)
        write_metadata(mdir, meta)
        return
    if state == "incompatible":
        fail(f"Incompatible host: {detail}")

    # Built before anything is allowed to touch the host: previous_metadata()
    # refuses on an unreadable record, and that refusal is only worth having if it
    # happens while the host is still untouched.
    mdir = metadata_dir(src)
    meta: dict = new_metadata(
        src, previous_metadata(mdir), mode="patch-only" if args.patch_only else "full"
    )
    host_backup_recorded = False

    if state == "partial":
        # Record before any reverse attempt: even an unreverseable partial host
        # gets a durable snapshot for manual recovery. The strongest detected
        # topology gives metadata a patch identity without mutating the host.
        detected, _marked, _total = detected_patch_topology(src)
        ensure_patch_transaction(meta, detected)
        record_host_backup(src, mdir, meta, detected)
        host_backup_recorded = True
        say(f"Pre-reverse backup recorded: {meta['host']['backup']}")
        reverse = select_reverse_patch(src)
        if reverse is not None:
            rb = run_git(src, "apply", "-R", str(reverse))
            say(
                f"Partial patch state detected; attempted reverse of {reverse.name} to "
                f"reach stock (rc={rb.returncode})."
            )
        else:
            # Some targets carry the patch and some do not (a Hermes update or a
            # `git checkout` put one back), so no patch reverses cleanly: `git apply
            # -R` needs every hunk present. Same way out as an outdated host, after
            # the backup above: return the targets to the checkout's own version.
            # Refusing here left /refine_fix unable to repair the plugin.
            restored, replaced = return_patch_targets_to_head(src, detected)
            say(f"Partial patch state detected; returned {restored} patch files to the checkout's own version.")
            if replaced:
                say(f"  Replaced files that differed from the checkout: {', '.join(replaced)}")
        state, detail = classify_host(src)
        if state not in ("stock", "patched"):
            fail(f"After reverse the host is still not installable: {state} — {detail}")
        if state == "patched":
            say("Reverse reached fully-patched state; nothing left to apply.")
            return
    revising = False
    if state == "outdated":
        # Recorded first, exactly as the partial path does: everything below
        # mutates the host. record_host_backup keeps the FIRST backup as the
        # restore target, so rollback still reaches the tree the user had before
        # any of our runs, not the superseded revision.
        detected, _marked, _total = detected_patch_topology(src)
        ensure_patch_transaction(meta, detected)
        record_host_backup(src, mdir, meta, detected)
        host_backup_recorded = True
        say(f"Superseded patch revision detected; backup recorded: {meta['host']['backup']}")
        restored, replaced = return_patch_targets_to_head(src, detected)
        say(f"Returned {restored} patch files to the checkout's own versions.")
        if replaced:
            # Said out loud, because this is the one mutation the dirty check
            # cannot cover: a host carrying markers is never classified dirty, so
            # a hand edit living beside the superseded patch is replaced here
            # without anything else in the run mentioning it.
            snapshots = list(meta["host"].get("extra_backups") or [])
            latest = snapshots[-1] if snapshots else meta["host"]["backup"]
            say(
                "Replaced the working copy of: " + ", ".join(replaced) + ". Those "
                "files carried the superseded patch, and any edit of your own beside "
                f"it went with it: this run's snapshot of them is {latest}, and "
                "`python install.py --rollback` puts the tree back from "
                f"{meta['host']['backup']}."
            )
        state, detail = classify_host(src)
        if state != "stock":
            fail(
                f"After removing the superseded revision the host is {state} — {detail}. "
                "Restore it with `python install.py --rollback`."
            )
        revising = True

    if state == "dirty":
        fail(
            "Patch-target files have user modifications. Commit or stash them, "
            "then re-run. Refusing to overwrite user work."
        )

    if state == "stock":
        # classify_host already proved a patch applies; pick it again here so the
        # backup, --check, apply and metadata all name the same one.
        chosen = select_patch(src)
        if chosen is None:
            fail(f"no bundled route patch applies to this host: {detail}")
        say(f"Applying host patch {chosen.name} (with pre-mutation backup)…")
        # Ahead of the backup: a refusal should leave nothing behind at all.
        ensure_patch_transaction(meta, chosen)
        check_patch_applies(src, chosen)
        if not host_backup_recorded:
            # The partial branch already recorded the true pre-run state; keep
            # that one. A second backup here would capture the reversed tree and
            # rollback would restore the installer's own intermediate state.
            record_host_backup(src, mdir, meta, chosen)
        # Persisted by record_host_backup before mutation; keep the explicit write
        # for the partial-then-stock path whose first backup already exists.
        meta.setdefault("host", {}).setdefault("patch", chosen.name)
        if revising:
            # The superseded name would make rollback and --status describe a
            # patch that is no longer on the host.
            meta["host"]["patch"] = chosen.name
        write_metadata(mdir, meta)
        apply_patch(src, mdir, chosen)
        compile_all(src, chosen)
        say("Host patch applied and compiled.")
    elif state == "patched":
        say("Host capability already present; leaving host untouched.")

    if args.patch_only:
        say("Memory budget:")
        raise_memory_limit(src, meta, include_host=True)
        write_metadata(mdir, meta)
        say("Done (--patch-only). Restart the gateway to load the new core.")
        return

    say("Installing Refine plugin…")
    # Before the copy starts, so a copy that dies mid-way is still removable.
    meta["plugin_dest"] = str(plugin_dest_for(src))
    write_metadata(mdir, meta)
    dest = install_plugin(meta, src)
    say(f"Plugin files → {dest} ({len(meta.get('plugin_files') or [])} files)")
    # And again: the file list is only known after the copy, and everything below
    # here -- import verification, capability verification -- can still fail().
    write_metadata(mdir, meta)
    say(f"Metadata → {mdir / METADATA_NAME}")
    verified = verify_plugin_imports(Path(dest), python_of(src), src)

    # Synthetic end-to-end smoke: a real invocation-bound host facade must make
    # exactly one request and the installed Refine proposer must parse its reply.
    # The subprocess gets an empty disposable HERMES_HOME, so no real trajectory,
    # credentials, journal, or memory can enter the probe.
    ver = capability_script(src, Path(dest))
    import tempfile as _tf
    with _tf.NamedTemporaryFile("w", suffix="_capver.py", delete=False, encoding="utf-8") as tf:
        tf.write(ver)
        cap_script = tf.name
    try:
        with _tf.TemporaryDirectory(prefix="refine-capability-home-") as cap_home:
            r = subprocess.run(
                [python_of(src), cap_script], capture_output=True, text=True, timeout=120,
                env={
                    **os.environ,
                    "HERMES_HOME": cap_home,
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
            )
        if "CAPABILITY_OK" not in (r.stdout or ""):
            fail(f"capability verification failed:\n{r.stdout}\n{r.stderr}")
    finally:
        os.unlink(cap_script)
    say(
        "Capability verified: invocation-bound facade reached the installed "
        "proposer once in a disposable HERMES_HOME."
    )

    say("Memory budget:")
    raise_memory_limit(src, meta, include_host=True)
    write_metadata(mdir, meta)

    if verified != "verified":
        # The banner is the only line most people read, so it must not read the
        # same after an unverified import as after a verified one. "host-unresolved"
        # counts as unverified HERE specifically: the capability check just above
        # proved this interpreter resolves the host, so a plugin import that failed
        # on a host module is a contradiction, not an explanation. Exit stays 0 --
        # the copy may well be fine, and refusing would block installs whose
        # environment simply cannot import Hermes.
        say(f"\nINSTALLED, PLUGIN IMPORT NOT VERIFIED ({verified}). Next steps:")
    else:
        say("\nSUCCESS. Next steps:")
    say("  1. Restart the gateway OUTSIDE its own process, as root (an administrator shell):")
    say("     systemd-run --unit=refine-gw-restart --collect -- systemctl restart hermes-gateway")
    say("  2. Verify: /refine-cycle status  (or refine_run in a turn)")
    # Hermes loads every plugin's desktop half switched off (its opt-in posture),
    # and the plugin cannot flip that switch. Without this line the Update / Fix
    # buttons are simply absent and the user has no reason to suspect a switch.
    say("  3. Hermes desktop app: Capabilities > Plugins > Refine Cycle > Desktop")
    say("     - switch ON, for the Update / Fix buttons in the status bar.")
    say("  Rollback: python install.py --rollback")


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hermes-src", help="path to the Hermes checkout")
    ap.add_argument("--patch-only", action="store_true", help="only ensure the host capability")
    ap.add_argument("--plugin-only", action="store_true", help="install only plugin files (no host patch)")
    ap.add_argument("--rollback", action="store_true", help="restore host from backup; remove plugin")
    ap.add_argument("--status", action="store_true", help="report detected state without changes")
    ap.add_argument("--json", action="store_true",
                    help="with --status, print the report as one line of JSON")
    ap.add_argument("--plugin-mode", choices=["remove", "keep"], default="remove",
                    help="what to do with plugin files during rollback")
    args = ap.parse_args(argv)

    # --rollback undoes whatever the recorded install changed; there is no
    # host-only or plugin-only rollback. Accepting the flags silently would let
    # `--plugin-only --rollback` restore the host from the backup zip -- an
    # un-patch of the live core, asked for by a user who said "plugin only".
    if args.rollback and (args.patch_only or args.plugin_only):
        fail(
            "--rollback cannot be combined with --patch-only or --plugin-only: "
            "rollback reverses whatever the recorded install did. Use --plugin-mode "
            "keep to leave the plugin files in place."
        )

    if args.status:
        do_status(args)
    elif args.rollback:
        do_rollback(args)
    else:
        do_install(args)


if __name__ == "__main__":
    main(sys.argv[1:])
