# repolattice

`repolattice` maintains hierarchical and multi-view module documentation in `.repolattice/` and keeps it synchronized with code changes through lightweight lifecycle pointers and Git `pre-commit` checks.

## Principles

- **Zero external inference**: `repolattice` makes no network calls and invokes no external model. It delivers deterministic file-path hints and structural checks directly to the developer or editing environment.
- **Zero CLI overhead during coding**: Editing workflows never need to invoke `repolattice` commands.
  - **On read**: Lifecycle hooks emit a one-line pointer naming unread `.repolattice/docs/*.md` paths associated with newly accessed files, without dumping file contents into context or repeating already-read paths.
  - **On write and commit**: Turn-completion hooks and `.git/hooks/pre-commit` deterministically verify structural bounds and prompt once when code inside a module changes without a corresponding documentation edit.
- **Flexible decomposition constraints**: Six orthogonal parameters in `.repolattice/lattice.toml` (`require_full_coverage`, `align_to_directories`, `disjoint_within_view`, `max_views`, `max_modules_per_file`, `max_doc_lines`) unify strict directory trees, semantic trees, orthogonal multi-view hierarchies, and sparse overlapping module graphs.

## Setup

```bash
pip install repolattice

# Install the lifecycle hook plugin once per machine:
repolattice install-plugin

# Initialize .repolattice/ and .git/hooks/pre-commit in a repository:
repolattice init --preset multi-view

# Or auto-bootstrap a validated multi-view lattice via zero-inference static analysis:
repolattice bootstrap --preset multi-view
```

## Manifest Layout (`.repolattice/lattice.toml`)

```toml
[lattice]
tracked_globs = ["src/**/*.py"]
exclude_globs = ["tests/**", "**/__pycache__/**"]

[constraints]
require_full_coverage = true
align_to_directories = false
disjoint_within_view = true
max_views = 3
max_modules_per_file = 6
max_doc_lines = 80

[[modules]]
id = "subsystem-core"
name = "Core Execution Subsystem"
view = "subsystem"
parent = ""
globs = ["src/app/core/**"]
doc = "docs/subsystem-core.md"

[[modules]]
id = "flow-request"
name = "End-to-End Request Lifecycle"
view = "dataflow"
parent = ""
globs = ["src/app/api/routes.py", "src/app/core/dispatcher.py"]
doc = "docs/flow-request.md"
```
