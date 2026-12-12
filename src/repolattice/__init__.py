# Purpose and design:
#   Exposes the public Python package surface for RepoLattice: version metadata, declarative
#   schema types and validation helpers, Git `pre-commit` hook installation and execution, and
#   coding-agent lifecycle hook handlers.
#
# Public components:
#   - __version__: `str`
#     Package semantic version string (`"0.1.0"`).
#     Example: `import repolattice; print(repolattice.__version__)`
#
#   - Constraints, LatticeConfig, ModuleSpec, PRESETS, find_repo_root, glob_matches,
#     list_tracked_files, load_lattice, resolve_modules, validate_lattice:
#     Re-exported from `repolattice.schema` for manifest loading, path matching, and
#     constraint validation.
#     Example: `errs = repolattice.validate_lattice(Path("/repo"))`
#
#   - HOOK_MARKER, git_path, install_git_hook, run_pre_commit:
#     Re-exported from `repolattice.git_hook` for Git `pre-commit` enforcement.
#     Example: `repolattice.install_git_hook(Path("/repo"))`
#
#   - handle_post_tool_use, handle_pre_invocation, handle_stop, install_plugin:
#     Re-exported from `repolattice.agent_hooks` for plugin lifecycle hooks.
#     Example: `repolattice.install_plugin(Path.home() / ".gemini/config/plugins/repolattice")`

from __future__ import annotations

from repolattice.agent_hooks import (
    handle_post_tool_use,
    handle_pre_invocation,
    handle_stop,
    install_plugin,
)
from repolattice.git_hook import (
    HOOK_MARKER,
    git_path,
    install_git_hook,
    run_pre_commit,
)
from repolattice.schema import (
    PRESETS,
    Constraints,
    LatticeConfig,
    ModuleSpec,
    find_repo_root,
    glob_matches,
    list_tracked_files,
    load_lattice,
    resolve_modules,
    validate_lattice,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "Constraints",
    "HOOK_MARKER",
    "LatticeConfig",
    "ModuleSpec",
    "PRESETS",
    "find_repo_root",
    "git_path",
    "glob_matches",
    "handle_post_tool_use",
    "handle_pre_invocation",
    "handle_stop",
    "install_git_hook",
    "install_plugin",
    "list_tracked_files",
    "load_lattice",
    "resolve_modules",
    "run_pre_commit",
    "validate_lattice",
]
