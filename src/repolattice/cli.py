# Purpose and design:
#   Provides the human- and hook-facing command-line entry point for setting up a repository
#   (`init`), validating `.repolattice/lattice.toml` (`validate`), installing the Git `pre-commit`
#   hook and agent plugin (`install`), and serving lifecycle/Git hook callbacks (`hook`).
#   Coding agents editing a repository never need to invoke this CLI directly; all guidance
#   reaches them automatically through lifecycle hooks and `git commit`.
#
# Public components:
#   - init_repository(repo_root: Path, preset: str = "multi-view", install_git: bool = True) -> Path
#     Creates `.repolattice/lattice.toml` and `.repolattice/docs/root.md` initialized with the
#     chosen constraint `preset`, and optionally installs the Git `pre-commit` hook when `.git`
#     is present. Returns the created `lattice.toml` path.
#     Example: `manifest = init_repository(Path("/repo"), preset="multi-view")`
#
#   - build_parser() -> argparse.ArgumentParser
#     Constructs the argument parser for the `repolattice` executable (`init`, `bootstrap`,
#     `validate`, `install-plugin`, `install-git-hook`, `hook`).
#     Example: `args = build_parser().parse_args(["validate"])`
#
#   - main(argv: list[str] | None = None) -> int
#     Executes the parsed CLI command and returns a POSIX process exit status (`0` on success,
#     non-zero on validation or hook rejection).
#     Example: `raise SystemExit(main())`

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from repolattice import __version__
from repolattice.agent_hooks import (
    handle_post_tool_use,
    handle_pre_invocation,
    handle_stop,
    install_plugin,
)
from repolattice.bootstrap import bootstrap_static
from repolattice.git_hook import install_git_hook, run_pre_commit
from repolattice.schema import PRESETS, validate_lattice


def init_repository(
    repo_root: Path,
    preset: str = "multi-view",
    install_git: bool = True,
) -> Path:
    if preset not in PRESETS:
        raise ValueError(f"Unknown preset `{preset}`; choose from {sorted(PRESETS)}")
    repo_root = repo_root.resolve()
    rl_dir = repo_root / ".repolattice"
    docs_dir = rl_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    manifest = rl_dir / "lattice.toml"
    if manifest.exists():
        raise FileExistsError(f"Manifest already exists: {manifest}")

    p = PRESETS[preset]
    b = lambda v: "true" if v else "false"
    toml_text = (
        "[lattice]\n"
        'tracked_globs = ["**/*.py"]\n'
        'exclude_globs = ["tests/**", "**/__pycache__/**"]\n\n'
        "[constraints]\n"
        f"require_full_coverage = {b(bool(p['require_full_coverage']))}\n"
        f"align_to_directories = {b(bool(p['align_to_directories']))}\n"
        f"disjoint_within_view = {b(bool(p['disjoint_within_view']))}\n"
        f"max_views = {int(p['max_views'])}\n"
        f"max_modules_per_file = {int(p['max_modules_per_file'])}\n"
        f"max_doc_lines = {int(p['max_doc_lines'])}\n\n"
        "[[modules]]\n"
        'id = "root"\n'
        'name = "Repository Root"\n'
        'view = "architecture"\n'
        'parent = ""\n'
        'globs = ["**"]\n'
        'doc = "docs/root.md"\n'
    )
    manifest.write_text(toml_text, encoding="utf-8")
    root_doc = docs_dir / "root.md"
    if not root_doc.exists():
        root_doc.write_text(
            "# Repository Root\n\n"
            "Cross-module invariants and non-obvious architectural contracts for this repository.\n",
            encoding="utf-8",
        )
    if install_git and (repo_root / ".git").exists():
        install_git_hook(repo_root)
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repolattice",
        description="Hierarchical and multi-view module documentation synchronization.",
    )
    parser.add_argument("--version", action="version", version=f"repolattice {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .repolattice/ and optional Git pre-commit hook")
    p_init.add_argument("--repo", type=Path, default=Path.cwd(), help="Target repository root")
    p_init.add_argument("--preset", choices=sorted(PRESETS), default="multi-view")
    p_init.add_argument("--no-git-hook", action="store_true", help="Skip installing .git/hooks/pre-commit")

    p_boot = sub.add_parser("bootstrap", help="Zero-inference static analysis to initialize .repolattice/")
    p_boot.add_argument("--repo", type=Path, default=Path.cwd(), help="Target repository root")
    p_boot.add_argument("--src-dir", type=str, default=None, help="Optional relative source root (e.g. src/pkg)")
    p_boot.add_argument("--preset", choices=sorted(PRESETS), default="multi-view")
    p_boot.add_argument("--max-subsystems", type=int, default=24)
    p_boot.add_argument("--overwrite", action="store_true", help="Overwrite existing .repolattice/lattice.toml")
    p_boot.add_argument("--no-git-hook", action="store_true", help="Skip installing .git/hooks/pre-commit")

    p_val = sub.add_parser("validate", help="Validate .repolattice/lattice.toml and module docs")
    p_val.add_argument("--repo", type=Path, default=Path.cwd(), help="Target repository root")

    p_git = sub.add_parser("install-git-hook", help="Install Git pre-commit hook in a repository")
    p_git.add_argument("--repo", type=Path, default=Path.cwd(), help="Target repository root")

    p_plug = sub.add_parser("install-plugin", help="Install lifecycle hook plugin bundle")
    p_plug.add_argument(
        "--target",
        type=Path,
        default=Path(".agents") / "plugins" / "repolattice",
        help="Destination plugin directory",
    )

    p_hook = sub.add_parser("hook", help="Internal lifecycle and Git hook dispatcher")
    p_hook.add_argument(
        "event",
        choices=["post-tool", "pre-invocation", "stop", "pre-commit"],
    )
    p_hook.add_argument("--repo", type=Path, default=Path.cwd())
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "init":
        manifest = init_repository(
            args.repo,
            preset=args.preset,
            install_git=not args.no_git_hook,
        )
        print(f"Initialized {manifest}")
        return 0

    if args.command == "bootstrap":
        manifest = bootstrap_static(
            args.repo,
            src_dir=args.src_dir,
            preset=args.preset,
            install_git=not args.no_git_hook,
            max_subsystems=args.max_subsystems,
            overwrite=args.overwrite,
        )
        print(f"Bootstrapped {manifest}")
        return 0

    if args.command == "validate":
        errors = validate_lattice(args.repo)
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        print("OK")
        return 0

    if args.command == "install-git-hook":
        hook_path = install_git_hook(args.repo)
        print(f"Installed Git pre-commit hook at {hook_path}")
        return 0

    if args.command == "install-plugin":
        dest = install_plugin(args.target)
        print(f"Installed plugin at {dest}")
        return 0

    if args.command == "hook":
        if args.event == "pre-commit":
            code, msg = run_pre_commit(args.repo)
            if msg:
                print(msg, file=sys.stderr)
            return code

        raw_in = sys.stdin.read().strip()
        payload = json.loads(raw_in) if raw_in else {}
        if args.event == "post-tool":
            out = handle_post_tool_use(payload)
        elif args.event == "pre-invocation":
            out = handle_pre_invocation(payload)
        else:
            out = handle_stop(payload)
        sys.stdout.write(json.dumps(out) + "\n")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
