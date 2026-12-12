---
name: repolattice
description: >-
  Author or reorganize hierarchical and multi-view module documentation in .repolattice/
  for a codebase so cross-file contracts and non-obvious invariants stay synchronized.
---

# Authoring `.repolattice/` Module Decomposition

Use this procedure when initializing or restructuring `.repolattice/` in a repository.
During ordinary coding tasks, lifecycle hooks and `.git/hooks/pre-commit` automatically surface
relevant `.repolattice/docs/*.md` paths on file access and verify synchronization on edits and
commits without requiring any custom CLI calls.

## Structure of `.repolattice/`

1. `.repolattice/lattice.toml`:
   - `[lattice]`: `tracked_globs` and `exclude_globs` selecting source files.
   - `[constraints]`:
     - `require_full_coverage`: every tracked source file belongs to at least one module.
     - `align_to_directories`: module globs align strictly to `<dir>/**` subtrees.
     - `disjoint_within_view`: sibling modules sharing `(view, parent)` do not overlap.
     - `max_views`: maximum number of orthogonal decomposition views (e.g., `subsystem`, `dataflow`, `state-contract`).
     - `max_modules_per_file`: upper bound on how many modules any single file belongs to.
     - `max_doc_lines`: line limit per module markdown file to keep documentation concise.
   - `[[modules]]`: entries with `id`, `name`, `view`, `parent`, `globs`, and `doc = "docs/<id>.md"`.

2. `.repolattice/docs/<id>.md`:
   - Document ONLY cross-file contracts, hidden couplings across files or directories, shared state/lifecycle invariants, and warnings where legacy symbols or stale comments could mislead a partial reader.
   - Do not repeat single-file function signatures or obvious implementation details visible from reading one file directly.
   - Keep every document concise and within `max_doc_lines`.
