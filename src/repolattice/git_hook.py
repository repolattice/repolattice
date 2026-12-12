# Purpose and design:
#   Implements Git `pre-commit` hook installation and execution for RepoLattice so that
#   structural constraints and module documentation synchronization are enforced through
#   ordinary `git commit` operations without requiring any custom CLI calls during editing.
#   First, `run_pre_commit` validates `.repolattice/lattice.toml` and blocks on any structural
#   violation. Second, if staged source files belong to modules whose documentation files are
#   not staged, it records the staged index tree hash (`git write-tree`) and blocks once with
#   the exact module doc paths to inspect; re-running `git commit` on the unchanged staged
#   index confirms that the documentation remains accurate and allows the commit to proceed.
#
# Public components:
#   - HOOK_MARKER: `str`
#     Sentinel comment embedded in installed `.git/hooks/pre-commit` scripts so RepoLattice
#     can identify and refresh its managed hook cleanly.
#     Example: `if HOOK_MARKER in text: ...`
#
#   - git_path(repo_root: Path, rel: str) -> Path
#     Resolves a Git metadata path (supporting both standard `.git/` directories and worktree
#     `gitdir:` pointers) via `git rev-parse --git-path <rel>`.
#     Example: `hook_file = git_path(Path("/repo"), "hooks/pre-commit")`
#
#   - install_git_hook(repo_root: Path, python_executable: str | None = None) -> Path
#     Writes an executable `pre-commit` hook script in `repo_root`'s Git hooks directory that
#     invokes `repolattice hook pre-commit`, preserving or chaining any pre-existing non-managed
#     hook is avoided in favor of explicit fail-loud refusal if a foreign hook exists.
#     Example: `path = install_git_hook(Path("/repo"))`
#
#   - run_pre_commit(repo_root: Path) -> tuple[int, str]
#     Validates `.repolattice/lattice.toml` and checks staged files against module documentation.
#     Returns `(exit_code, message)` where `exit_code == 0` allows the commit and `1` blocks it
#     with an actionable diagnostic naming the exact `.repolattice/...` files to inspect or edit.
#     Example: `code, msg = run_pre_commit(Path.cwd())`

from __future__ import annotations

from pathlib import Path
import stat
import subprocess
import sys

from repolattice.schema import load_lattice, resolve_modules, validate_lattice

HOOK_MARKER = "# managed-by: repolattice"


def git_path(repo_root: Path, rel: str) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-path", rel],
        capture_output=True,
        text=True,
        check=True,
    )
    out = Path(proc.stdout.strip())
    return out if out.is_absolute() else (repo_root / out).resolve()


def install_git_hook(repo_root: Path, python_executable: str | None = None) -> Path:
    hook_path = git_path(repo_root, "hooks/pre-commit")
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8")
        if HOOK_MARKER not in existing:
            raise RuntimeError(f"Refusing to overwrite existing unmanaged Git hook: {hook_path}")
    py = python_executable or sys.executable
    script = (
        "#!/usr/bin/env sh\n"
        f"{HOOK_MARKER}\n"
        f'exec "{py}" -m repolattice.cli hook pre-commit\n'
    )
    hook_path.write_text(script, encoding="utf-8")
    hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook_path


def _staged_files(repo_root: Path) -> set[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--cached", "--name-only"],
        capture_output=True,
        text=True,
        check=True,
    )
    return {line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()}


def _staged_tree_hash(repo_root: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "write-tree"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def run_pre_commit(repo_root: Path) -> tuple[int, str]:
    manifest = repo_root / ".repolattice" / "lattice.toml"
    if not manifest.is_file():
        return 0, ""

    errors = validate_lattice(repo_root)
    if errors:
        lines = ["[repolattice] Commit blocked by module structure validation:"]
        for err in errors:
            lines.append(f"  - {err}")
        return 1, "\n".join(lines)

    staged = _staged_files(repo_root)
    if not staged:
        return 0, ""

    cfg = load_lattice(repo_root)
    candidate_files = sorted(f for f in staged if not f.startswith(".repolattice/"))
    if not candidate_files:
        return 0, ""

    _, by_file = resolve_modules(cfg, candidate_files)
    unstaged_docs: dict[str, str] = {}
    for f in candidate_files:
        for mod in by_file.get(f, []):
            if not mod.sync_on_write:
                continue
            doc_rel = mod.doc_rel_path()
            if doc_rel not in staged:
                unstaged_docs[mod.id] = f"{doc_rel} ({mod.name})"

    stamp_file = git_path(repo_root, "repolattice_confirmed_tree")
    if not unstaged_docs:
        if stamp_file.exists():
            stamp_file.unlink()
        return 0, ""

    tree_hash = _staged_tree_hash(repo_root)
    if stamp_file.is_file() and stamp_file.read_text(encoding="utf-8").strip() == tree_hash:
        return 0, ""

    stamp_file.write_text(tree_hash + "\n", encoding="utf-8")
    lines = ["[repolattice] Staged code touches module(s) with unmodified documentation:"]
    for mod_id in sorted(unstaged_docs):
        lines.append(f"  - {mod_id}: {unstaged_docs[mod_id]}")
    lines.append(
        "Inspect the listed file(s) to verify cross-file contracts still hold. "
        "Edit and `git add` any doc that needs updating, or re-run `git commit` unchanged to confirm accuracy."
    )
    return 1, "\n".join(lines)
