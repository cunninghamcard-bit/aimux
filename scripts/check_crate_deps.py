#!/usr/bin/env python3
"""Verify crate layering and dependency-edge invariants (RFC-0044 §8, RFC-0051 §9.1).

Checks:
  1. `aimux-provider` has zero internal dependencies (normal, dev, or build).
  2. `aimux-provider` transitive closure excludes `reqwest` and internal crates.
  3. `aimux-provider` non-dev transitive closure enables no forbidden `tokio` features.
  4. `aimux-provider-utils` internal deps are restricted to `aimux-provider`.
  5. `aimux` excludes direct `aimux-providers`/`reqwest`, non-dev `tokio/net`,
     and retired `aimux-core` does not appear in metadata.
  6. L1 no-reexport invariant (extended by Rule 11 below).
  7. `aimux` direct and transitive deps (normal/dev/build) exclude `aimux-devtools`.
  8. `aimux-devtools` internal deps (direct & transitive, normal/dev/build) are
     restricted to `aimux-provider`, `aimux-provider-utils`, and `aimux`.
  9. `aimux-providers` excludes `aimux-devtools` across all dep kinds and excludes
     `aimux` from non-dev deps (`ALLOW_PROVIDERS_DEV_DEP_ON_AIMUX` tightens in C6b).
 10. All 4 core library crates (`aimux-provider`, `aimux-provider-utils`, `aimux`,
     `aimux-providers`) exclude `tracing-subscriber` across all dep kinds.
 11. L1 no-reexport covers `aimux/src`, `aimux-devtools/src`, and `aimux-providers/src`.
 Plus C7 (`aimux-core` refs) and C5b (devtools globals / `TraceLayer` / `wrap_model`).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import deque
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_TOKIO_FEATURES = frozenset(
    {
        "net",
        "io-util",
        "io-std",
        "process",
        "signal",
        "fs",
        "full",
        "rt-multi-thread",
    }
)

ALLOWED_PROVIDER_UTILS_INTERNAL_DEPS = frozenset({"aimux-provider"})
ALLOWED_DEVTOOLS_INTERNAL_DEPS = frozenset(
    {"aimux-provider", "aimux-provider-utils", "aimux"}
)
CORE_LIBRARY_CRATES = (
    "aimux-provider",
    "aimux-provider-utils",
    "aimux",
    "aimux-providers",
)
# RFC-0051 C6a temporary toggle: `aimux-providers` retains `[dev-dependencies] aimux`
# until C6b migrates the remaining non-recording provider tests and sets this to False.
ALLOW_PROVIDERS_DEV_DEP_ON_AIMUX = True

L1_FORBIDDEN_REEXPORTS = (
    ("aimux", r"\bpub\s+use\s+(::)?(aimux_provider|aimux_provider_utils|aimux_devtools)\b"),
    ("aimux-devtools", r"\bpub\s+use\s+(::)?(aimux_provider|aimux_provider_utils|aimux)\b"),
    ("aimux-providers", r"\bpub\s+use\s+(::)?(aimux_provider|aimux_provider_utils|aimux|aimux_devtools)\b"),
)

AIMUX_CORE_REF_RE = re.compile(r"\baimux[-_]core\b")
DEVTOOLS_GLOBAL_RE = re.compile(
    r"\b(RECORDER|SESSION_STORE|SESSION_INFERER|INFER_ENV_CHECKED|AIMUX_SESSION_INFER)\b"
    r"|\bstruct\s+TraceLayer\b"
)
WRAP_MODEL_RE = re.compile(r"\bfn\s+wrap_model\b")

# Historical / provenance records and this gate's own implementation/tests that
# legitimately mention the pre-C7 crate name.
AIMUX_CORE_ALLOWLIST_FILES = frozenset(
    {
        "CHANGELOG.md",
        "contract-tests/dto/sources.json",
        "docs/upgrading-to-0.7.md",
        "scripts/check_crate_deps.py",
        "scripts/tests/test_check_crate_deps.py",
    }
)

AIMUX_CORE_ALLOWLIST_PREFIXES = (
    "rfc/",
    "docs/quality-audit/",
    "docs/internal/",
    "docs/plan/",
    "reference/",
)

_WALK_SKIP_DIRS = frozenset(
    {
        ".git",
        "target",
        "node_modules",
        ".dart_tool",
        "__pycache__",
        "dist",
    }
)


def _is_internal_crate(name: str, workspace_names: set[str]) -> bool:
    return name in workspace_names or name == "aimux" or name.startswith("aimux-")


def load_cargo_metadata(repo_root: Path) -> dict[str, Any]:
    result = subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--locked"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        # Fallback without --locked if lockfile is being updated locally
        result = subprocess.run(
            ["cargo", "metadata", "--format-version", "1"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    if result.returncode != 0:
        raise RuntimeError(f"cargo metadata failed:\n{result.stderr.strip()}")
    return json.loads(result.stdout)


def _index_metadata(
    metadata: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
    pkg_by_id = {pkg["id"]: pkg for pkg in metadata["packages"]}
    node_by_id = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    workspace_ids = set(metadata.get("workspace_members", []))
    workspace_by_name = {
        pkg_by_id[pid]["name"]: pid for pid in workspace_ids if pid in pkg_by_id
    }
    return pkg_by_id, node_by_id, workspace_by_name


def _transitive_closure(
    start_id: str,
    node_by_id: dict[str, dict[str, Any]],
    *,
    include_dev: bool,
) -> set[str]:
    visited: set[str] = set()
    queue: deque[str] = deque([start_id])
    while queue:
        current = queue.popleft()
        if current in visited:
            continue
        visited.add(current)
        node = node_by_id.get(current, {})
        for dep in node.get("deps", []):
            dep_id = dep["pkg"]
            kinds = dep.get("dep_kinds") or []
            if not include_dev and kinds:
                # Keep edge only if at least one dep_kind is normal (None) or build ("build")
                if all(k.get("kind") == "dev" for k in kinds):
                    continue
            if dep_id not in visited:
                queue.append(dep_id)
    visited.discard(start_id)
    return visited


def _requested_tokio_features(
    closure_ids: set[str],
    start_id: str,
    pkg_by_id: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """Inspect declared non-dev dependency specs on `tokio` in `start_id`'s closure.

    Reading per-package dependency declarations avoids false positives from
    Cargo workspace feature unification (other workspace members enable
    `tokio/net`, which appears on the resolved `tokio` node in `resolve.nodes`
    even when `aimux-provider` itself never requests it).
    """
    hits: dict[str, list[str]] = {}
    for pid in {start_id} | closure_ids:
        pkg = pkg_by_id.get(pid)
        if not pkg:
            continue
        for dep in pkg.get("dependencies", []):
            if dep.get("name") != "tokio":
                continue
            if dep.get("kind") == "dev":
                continue
            feats = set(dep.get("features") or [])
            bad = sorted(feats & FORBIDDEN_TOKIO_FEATURES)
            if bad:
                hits[pkg["name"]] = bad
    return hits


def check_metadata(metadata: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    pkg_by_id, node_by_id, workspace_by_name = _index_metadata(metadata)
    workspace_names = set(workspace_by_name.keys())

    # Guard against `aimux-core` re-entering the workspace or dependency graph (RFC-0044 C7).
    if "aimux-core" in workspace_by_name:
        errors.append("retired workspace member `aimux-core` must not exist (renamed to `aimux`)")
    for pkg in metadata.get("packages", []):
        if pkg.get("name") == "aimux-core":
            errors.append("retired crate `aimux-core` must not appear in dependency metadata")
        for dep in pkg.get("dependencies", []):
            if dep.get("name") == "aimux-core":
                kind = dep.get("kind") or "normal"
                errors.append(
                    f"crate `{pkg.get('name')}` must not depend on retired crate `aimux-core` ({kind} dependency)"
                )

    if "aimux-provider" not in workspace_by_name:
        errors.append("workspace member `aimux-provider` not found in cargo metadata")
        return errors

    provider_id = workspace_by_name["aimux-provider"]
    provider_pkg = pkg_by_id[provider_id]

    # 1. aimux-provider has zero aimux / aimux-* / workspace dependencies (normal, dev, build)
    for dep in provider_pkg.get("dependencies", []):
        dep_name = dep["name"]
        if _is_internal_crate(dep_name, workspace_names):
            kind = dep.get("kind") or "normal"
            errors.append(
                f"aimux-provider must not depend on internal crate `{dep_name}` ({kind} dependency)"
            )

    # 2. aimux-provider transitive closure (including dev) must not contain reqwest or workspace crates
    all_closure = _transitive_closure(provider_id, node_by_id, include_dev=True)
    for pid in sorted(all_closure):
        name = pkg_by_id[pid]["name"]
        if name == "reqwest":
            errors.append("aimux-provider transitive dependency graph includes `reqwest`")
        if _is_internal_crate(name, workspace_names):
            errors.append(
                f"aimux-provider transitive dependency graph includes internal crate `{name}`"
            )

    # 3. aimux-provider non-dev transitive closure must not enable forbidden tokio features
    normal_closure = _transitive_closure(provider_id, node_by_id, include_dev=False)
    bad_tokio = _requested_tokio_features(normal_closure, provider_id, pkg_by_id)
    for requester, feats in sorted(bad_tokio.items()):
        errors.append(
            f"aimux-provider dependency `{requester}` enables forbidden tokio features: {', '.join(feats)}"
        )

    # 4. aimux-provider-utils may only depend on aimux-provider, never on
    #    aimux or higher workspace crates.
    if "aimux-provider-utils" not in workspace_by_name:
        errors.append("workspace member `aimux-provider-utils` not found in cargo metadata")
    else:
        utils_id = workspace_by_name["aimux-provider-utils"]
        utils_pkg = pkg_by_id[utils_id]
        for dep in utils_pkg.get("dependencies", []):
            dep_name = dep["name"]
            if _is_internal_crate(dep_name, workspace_names) and (
                dep_name not in ALLOWED_PROVIDER_UTILS_INTERNAL_DEPS
            ):
                kind = dep.get("kind") or "normal"
                errors.append(
                    f"aimux-provider-utils must not depend on internal crate `{dep_name}` ({kind} dependency)"
                )
        utils_closure = _transitive_closure(utils_id, node_by_id, include_dev=True)
        for pid in sorted(utils_closure):
            name = pkg_by_id[pid]["name"]
            if _is_internal_crate(name, workspace_names) and (
                name not in ALLOWED_PROVIDER_UTILS_INTERNAL_DEPS
            ):
                errors.append(
                    f"aimux-provider-utils transitive dependency graph includes forbidden internal crate `{name}`"
                )

    # 5 & 7. aimux: no direct aimux-providers/reqwest, no non-dev tokio/net, no aimux-devtools.
    if "aimux" not in workspace_by_name:
        errors.append("workspace member `aimux` not found in cargo metadata")
    else:
        aimux_id = workspace_by_name["aimux"]
        for dep in pkg_by_id[aimux_id].get("dependencies", []):
            dep_name = dep["name"]
            if dep_name in ("aimux-providers", "reqwest", "aimux-devtools"):
                kind = dep.get("kind") or "normal"
                errors.append(f"aimux must not depend on `{dep_name}` ({kind} dependency)")
            if dep_name == "tokio" and dep.get("kind") != "dev" and "net" in (dep.get("features") or []):
                errors.append("aimux non-dev `tokio` dependency must not enable feature `net`")
        for pid in sorted(_transitive_closure(aimux_id, node_by_id, include_dev=True)):
            if pkg_by_id[pid]["name"] == "aimux-devtools":
                errors.append("aimux transitive dependency graph must not include `aimux-devtools`")

    # 8. aimux-devtools: internal deps restricted to ALLOWED_DEVTOOLS_INTERNAL_DEPS.
    if "aimux-devtools" not in workspace_by_name:
        errors.append("workspace member `aimux-devtools` not found in cargo metadata")
    else:
        devtools_id = workspace_by_name["aimux-devtools"]
        for dep in pkg_by_id[devtools_id].get("dependencies", []):
            dep_name = dep["name"]
            if _is_internal_crate(dep_name, workspace_names) and dep_name not in ALLOWED_DEVTOOLS_INTERNAL_DEPS:
                kind = dep.get("kind") or "normal"
                errors.append(f"aimux-devtools must not depend on internal crate `{dep_name}` ({kind} dependency)")
        for pid in sorted(_transitive_closure(devtools_id, node_by_id, include_dev=True)):
            name = pkg_by_id[pid]["name"]
            if _is_internal_crate(name, workspace_names) and name not in ALLOWED_DEVTOOLS_INTERNAL_DEPS:
                errors.append(f"aimux-devtools transitive dependency graph includes forbidden internal crate `{name}`")

    # 9. aimux-providers: zero aimux-devtools (all kinds), zero non-dev aimux (tightens in C6b).
    if "aimux-providers" not in workspace_by_name:
        errors.append("workspace member `aimux-providers` not found in cargo metadata")
    else:
        providers_id = workspace_by_name["aimux-providers"]
        for dep in pkg_by_id[providers_id].get("dependencies", []):
            dep_name, kind = dep["name"], dep.get("kind") or "normal"
            if dep_name == "aimux-devtools":
                errors.append(f"aimux-providers must not depend on `aimux-devtools` ({kind} dependency)")
            if dep_name == "aimux" and (not ALLOW_PROVIDERS_DEV_DEP_ON_AIMUX or kind != "dev"):
                errors.append(f"aimux-providers must not depend on `aimux` ({kind} dependency)")
        for pid in sorted(_transitive_closure(providers_id, node_by_id, include_dev=True)):
            if pkg_by_id[pid]["name"] == "aimux-devtools":
                errors.append("aimux-providers transitive dependency graph must not include `aimux-devtools`")
        include_dev_aimux = not ALLOW_PROVIDERS_DEV_DEP_ON_AIMUX
        for pid in sorted(_transitive_closure(providers_id, node_by_id, include_dev=include_dev_aimux)):
            if pkg_by_id[pid]["name"] == "aimux":
                scope = "all" if include_dev_aimux else "non-dev"
                errors.append(f"aimux-providers {scope} transitive dependency graph must not include `aimux`")

    # 10. All 4 core library crates exclude `tracing-subscriber` across all dep kinds.
    for crate_name in CORE_LIBRARY_CRATES:
        crate_id = workspace_by_name.get(crate_name)
        if not crate_id:
            continue
        for dep in pkg_by_id[crate_id].get("dependencies", []):
            if dep["name"] == "tracing-subscriber":
                kind = dep.get("kind") or "normal"
                errors.append(f"{crate_name} must not depend on `tracing-subscriber` ({kind} dependency)")
        for pid in sorted(_transitive_closure(crate_id, node_by_id, include_dev=True)):
            if pkg_by_id[pid]["name"] == "tracing-subscriber":
                errors.append(f"{crate_name} transitive dependency graph must not include `tracing-subscriber`")

    return errors


def check_no_aimux_reexports(repo_root: Path) -> list[str]:
    """Rule 6 + Rule 11: L1 no-reexport across aimux, aimux-devtools, aimux-providers."""
    errors: list[str] = []
    for crate_dir, pattern in L1_FORBIDDEN_REEXPORTS:
        src_dir = repo_root / crate_dir / "src"
        if not src_dir.exists():
            errors.append(f"missing {src_dir}")
            continue
        reexport_re = re.compile(pattern)
        for path in sorted(src_dir.rglob("*.rs")):
            if "tests" in path.relative_to(src_dir).parts:
                continue
            rel = path.relative_to(repo_root).as_posix()
            raw_lines = path.read_text(encoding="utf-8").splitlines()
            stripped = "\n".join(line.split("//", 1)[0] for line in raw_lines)
            for match in reexport_re.finditer(stripped):
                lineno = stripped.count("\n", 0, match.start()) + 1
                errors.append(
                    f"{rel}:{lineno}: L1 violation: compatibility re-export of another crate ({raw_lines[lineno - 1].strip()})"
                )
    return errors


def _is_allowlisted_aimux_core_path(rel_posix: str) -> bool:
    if rel_posix in AIMUX_CORE_ALLOWLIST_FILES:
        return True
    return any(rel_posix.startswith(prefix) for prefix in AIMUX_CORE_ALLOWLIST_PREFIXES)


def _iter_repo_files(repo_root: Path) -> list[Path]:
    git_dir = repo_root / ".git"
    if git_dir.exists():
        result = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=repo_root,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            files = []
            for entry in result.stdout.split(b"\0"):
                if not entry:
                    continue
                path = repo_root / entry.decode("utf-8", errors="surrogateescape")
                if path.is_file() and not path.is_symlink():
                    files.append(path)
            return sorted(files)

    files = []
    for path in sorted(repo_root.rglob("*")):
        if any(part in _WALK_SKIP_DIRS for part in path.relative_to(repo_root).parts):
            continue
        if path.is_file() and not path.is_symlink():
            files.append(path)
    return files


def check_no_aimux_core_refs(repo_root: Path) -> list[str]:
    """Reject any `aimux_core` or `aimux-core` reference outside allowlisted history (RFC-0044 §8.3)."""
    errors: list[str] = []
    for path in _iter_repo_files(repo_root):
        rel_posix = path.relative_to(repo_root).as_posix()
        if _is_allowlisted_aimux_core_path(rel_posix):
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if AIMUX_CORE_REF_RE.search(line):
                errors.append(
                    f"{rel_posix}:{lineno}: RFC-0044 §8.3 violation: stale `aimux-core` / `aimux_core` reference ({line.strip()})"
                )
    return errors


def check_no_devtools_globals_or_wrap_model(repo_root: Path) -> list[str]:
    """Reject retired devtools globals / TraceLayer in `aimux/src` and `aimux-devtools/src`, and `wrap_model` in `aimux-provider/src` (RFC-0051 C5b+C6a)."""
    errors: list[str] = []

    for crate_dir in ("aimux", "aimux-devtools"):
        src_dir = repo_root / crate_dir / "src"
        if not src_dir.exists():
            errors.append(f"missing {src_dir}")
            continue
        for path in sorted(src_dir.rglob("*.rs")):
            if "tests" in path.relative_to(src_dir).parts:
                continue
            rel = path.relative_to(repo_root).as_posix()
            raw_lines = path.read_text(encoding="utf-8").splitlines()
            for lineno, raw_line in enumerate(raw_lines, 1):
                code = raw_line.split("//", 1)[0]
                match = DEVTOOLS_GLOBAL_RE.search(code)
                if match:
                    errors.append(
                        f"{rel}:{lineno}: RFC-0051 C5b violation: forbidden devtools global or TraceLayer `{match.group(0)}` ({raw_line.strip()})"
                    )

    provider_src = repo_root / "aimux-provider" / "src"
    if not provider_src.exists():
        errors.append(f"missing {provider_src}")
    else:
        for path in sorted(provider_src.rglob("*.rs")):
            if "tests" in path.relative_to(provider_src).parts:
                continue
            rel = path.relative_to(repo_root).as_posix()
            raw_lines = path.read_text(encoding="utf-8").splitlines()
            for lineno, raw_line in enumerate(raw_lines, 1):
                code = raw_line.split("//", 1)[0]
                match = WRAP_MODEL_RE.search(code)
                if match:
                    errors.append(
                        f"{rel}:{lineno}: RFC-0051 C5b violation: forbidden `wrap_model` hook ({raw_line.strip()})"
                    )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)

    metadata = load_cargo_metadata(args.repo_root)
    errors = (
        check_metadata(metadata)
        + check_no_aimux_reexports(args.repo_root)
        + check_no_aimux_core_refs(args.repo_root)
        + check_no_devtools_globals_or_wrap_model(args.repo_root)
    )
    if errors:
        for err in errors:
            print(f"crate dependency violation: {err}", file=sys.stderr)
        return 1
    print("crate dependency boundaries: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
