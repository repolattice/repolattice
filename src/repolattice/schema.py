# Purpose and design:
#   Defines the declarative data model, POSIX glob matcher, file-to-module resolver, and
#   structural constraint validator for a repository's `.repolattice/lattice.toml` manifest.
#   Instead of hardcoding separate validators for trees, orthogonal views, and overlapping
#   directed acyclic graphs, this module expresses every decomposition regime through six
#   orthogonal parameters in `Constraints`, keeping validation deterministic and compact.
#
# Public components:
#   - PRESETS: `dict[str, dict[str, bool | int]]`
#     Maps preset names (`"dir-tree"`, `"sem-tree"`, `"multi-view"`, `"overlap-dag"`) to
#     constraint dictionaries for initializing `.repolattice/lattice.toml`.
#     Example: `params = PRESETS["multi-view"]`
#
#   - Constraints: `@dataclass(frozen=True)`
#     Fields: `require_full_coverage: bool`, `align_to_directories: bool`,
#     `disjoint_within_view: bool`, `max_views: int`, `max_modules_per_file: int`,
#     `max_doc_lines: int`.
#     Principle: Captures structural bounds enforced identically at authoring and commit time.
#     Example: `c = Constraints(True, False, True, 3, 6, 80)`
#
#   - ModuleSpec: `@dataclass(frozen=True)`
#     Fields: `id: str`, `name: str`, `view: str`, `parent: str`,
#     `globs: tuple[str, ...]`, `doc: str`, `sync_on_write: bool = True`.
#     Public method `doc_rel_path(self) -> str`: returns the repository-relative POSIX path
#     `".repolattice/" + self.doc` for the module's documentation card.
#     Example: `m = ModuleSpec("core", "Core", "arch", "", ("src/core/**",), "docs/core.md"); m.doc_rel_path()`
#
#   - LatticeConfig: `@dataclass(frozen=True)`
#     Fields: `repo_root: Path`, `tracked_globs: tuple[str, ...]`,
#     `exclude_globs: tuple[str, ...]`, `constraints: Constraints`,
#     `modules: tuple[ModuleSpec, ...]`.
#     Principle: Immutable in-memory representation of `.repolattice/lattice.toml`.
#     Example: `cfg = load_lattice(Path("/repo"))`
#
#   - find_repo_root(start: Path) -> Path | None
#     Walks from `start` (or `start.parent` if `start` is a file) up through ancestor
#     directories and returns the first directory containing `.repolattice/lattice.toml`,
#     or `None` when outside a configured repository.
#     Example: `root = find_repo_root(Path.cwd())`
#
#   - glob_matches(path: str, pattern: str) -> bool
#     Matches a normalized POSIX relative path against a glob pattern where `*` matches
#     within one path segment, `?` matches one non-slash character, and `**` matches across
#     zero or more directory levels.
#     Example: `glob_matches("src/a/b.py", "src/**/*.py")  # True`
#
#   - load_lattice(repo_root: Path) -> LatticeConfig
#     Reads and parses `<repo_root>/.repolattice/lattice.toml` into a `LatticeConfig`,
#     raising `FileNotFoundError` or `ValueError` on missing or malformed manifests.
#     Example: `cfg = load_lattice(Path("/repo"))`
#
#   - list_tracked_files(config: LatticeConfig) -> list[str]
#     Scans `config.repo_root` (ignoring `.git/` and `.repolattice/`) and returns sorted
#     POSIX relative paths that match `config.tracked_globs` and do not match
#     `config.exclude_globs`.
#     Example: `files = list_tracked_files(cfg)`
#
#   - resolve_modules(config: LatticeConfig, files: list[str] | None = None)
#       -> tuple[dict[str, set[str]], dict[str, list[ModuleSpec]]]
#     Maps each `module.id` to its set of matching repository files and maps each file path
#     to the ordered list of `ModuleSpec` objects containing it.
#     Example: `by_mod, by_file = resolve_modules(cfg)`
#
#   - validate_lattice(repo_root: Path) -> list[str]
#     Checks `<repo_root>/.repolattice/lattice.toml` and all module documentation files
#     against every structural and size constraint, returning a list of violation messages
#     (empty when valid).
#     Example: `errors = validate_lattice(Path("/repo"))`

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import re
import subprocess
import tomllib

PRESETS: dict[str, dict[str, bool | int]] = {
    "dir-tree": {
        "require_full_coverage": True,
        "align_to_directories": True,
        "disjoint_within_view": True,
        "max_views": 1,
        "max_modules_per_file": 4,
        "max_doc_lines": 80,
    },
    "sem-tree": {
        "require_full_coverage": True,
        "align_to_directories": False,
        "disjoint_within_view": True,
        "max_views": 1,
        "max_modules_per_file": 4,
        "max_doc_lines": 80,
    },
    "multi-view": {
        "require_full_coverage": True,
        "align_to_directories": False,
        "disjoint_within_view": True,
        "max_views": 3,
        "max_modules_per_file": 6,
        "max_doc_lines": 80,
    },
    "overlap-dag": {
        "require_full_coverage": False,
        "align_to_directories": False,
        "disjoint_within_view": False,
        "max_views": 8,
        "max_modules_per_file": 6,
        "max_doc_lines": 80,
    },
}


@dataclass(frozen=True)
class Constraints:
    require_full_coverage: bool
    align_to_directories: bool
    disjoint_within_view: bool
    max_views: int
    max_modules_per_file: int
    max_doc_lines: int


@dataclass(frozen=True)
class ModuleSpec:
    id: str
    name: str
    view: str
    parent: str
    globs: tuple[str, ...]
    doc: str
    sync_on_write: bool = True

    def doc_rel_path(self) -> str:
        clean = self.doc.lstrip("/")
        return f".repolattice/{clean}"


@dataclass(frozen=True)
class LatticeConfig:
    repo_root: Path
    tracked_globs: tuple[str, ...]
    exclude_globs: tuple[str, ...]
    constraints: Constraints
    modules: tuple[ModuleSpec, ...]


def find_repo_root(start: Path) -> Path | None:
    cur = start.resolve()
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".repolattice" / "lattice.toml").is_file():
            return candidate
    return None


@lru_cache(maxsize=1024)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    norm = pattern.strip().lstrip("./")
    if norm.endswith("/"):
        norm = norm + "**"
    i = 0
    n = len(norm)
    out = ["^"]
    while i < n:
        if norm[i : i + 3] == "**/":
            out.append("(?:.+/)?")
            i += 3
        elif norm[i : i + 3] == "/**" and i + 3 == n:
            out.append("/.*")
            i += 3
        elif norm[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif norm[i] == "*":
            out.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def glob_matches(path: str, pattern: str) -> bool:
    norm_path = path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").strip()
    if norm_pat in {"**", "**/*"}:
        return bool(norm_path)
    return bool(_compile_glob(norm_pat).match(norm_path))


def load_lattice(repo_root: Path) -> LatticeConfig:
    manifest_path = repo_root.resolve() / ".repolattice" / "lattice.toml"
    raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    lat_tbl = raw.get("lattice", {})
    con_tbl = raw.get("constraints", {})
    mod_list = raw.get("modules", [])
    if not isinstance(mod_list, list):
        raise ValueError("`modules` in .repolattice/lattice.toml must be an array of tables")

    defaults = PRESETS["multi-view"]
    constraints = Constraints(
        require_full_coverage=bool(con_tbl.get("require_full_coverage", defaults["require_full_coverage"])),
        align_to_directories=bool(con_tbl.get("align_to_directories", defaults["align_to_directories"])),
        disjoint_within_view=bool(con_tbl.get("disjoint_within_view", defaults["disjoint_within_view"])),
        max_views=int(con_tbl.get("max_views", defaults["max_views"])),
        max_modules_per_file=int(con_tbl.get("max_modules_per_file", defaults["max_modules_per_file"])),
        max_doc_lines=int(con_tbl.get("max_doc_lines", defaults["max_doc_lines"])),
    )

    modules: list[ModuleSpec] = []
    for entry in mod_list:
        mod_id = str(entry.get("id", "")).strip()
        globs_raw = entry.get("globs", [])
        if not isinstance(globs_raw, list):
            raise ValueError(f"Module `{mod_id}` field `globs` must be a list of strings")
        modules.append(
            ModuleSpec(
                id=mod_id,
                name=str(entry.get("name", mod_id)).strip(),
                view=str(entry.get("view", "default")).strip() or "default",
                parent=str(entry.get("parent", "")).strip(),
                globs=tuple(str(g).strip() for g in globs_raw if str(g).strip()),
                doc=str(entry.get("doc", f"docs/{mod_id}.md")).strip(),
                sync_on_write=bool(entry.get("sync_on_write", True)),
            )
        )

    tracked = tuple(str(g) for g in lat_tbl.get("tracked_globs", ["**/*.py"]))
    excluded = tuple(str(g) for g in lat_tbl.get("exclude_globs", ["tests/**", "**/__pycache__/**"]))
    return LatticeConfig(
        repo_root=repo_root.resolve(),
        tracked_globs=tracked,
        exclude_globs=excluded,
        constraints=constraints,
        modules=tuple(modules),
    )


def list_tracked_files(config: LatticeConfig) -> list[str]:
    matched: list[str] = []
    root = config.repo_root
    if (root / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            for raw in proc.stdout.split(b"\x00"):
                if not raw:
                    continue
                rel = raw.decode("utf-8", errors="replace").replace("\\", "/")
                if rel.startswith((".git/", ".repolattice/")):
                    continue
                if any(glob_matches(rel, pat) for pat in config.tracked_globs):
                    if not any(glob_matches(rel, ex) for ex in config.exclude_globs):
                        matched.append(rel)
            matched.sort()
            return matched

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in {".git", ".repolattice", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
        ]
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for fname in filenames:
            rel = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            if any(glob_matches(rel, pat) for pat in config.tracked_globs):
                if not any(glob_matches(rel, ex) for ex in config.exclude_globs):
                    matched.append(rel)
    matched.sort()
    return matched


def resolve_modules(
    config: LatticeConfig,
    files: list[str] | None = None,
) -> tuple[dict[str, set[str]], dict[str, list[ModuleSpec]]]:
    tracked = list_tracked_files(config) if files is None else list(files)
    by_mod: dict[str, set[str]] = {m.id: set() for m in config.modules}
    by_file: dict[str, list[ModuleSpec]] = {f: [] for f in tracked}
    for mod in config.modules:
        for f in tracked:
            if any(glob_matches(f, g) for g in mod.globs):
                by_mod[mod.id].add(f)
                by_file[f].append(mod)
    return by_mod, by_file


def _is_directory_glob(pattern: str) -> bool:
    norm = pattern.strip().rstrip("/")
    if norm in {"**", "**/*"}:
        return True
    if norm.endswith("/**"):
        prefix = norm[:-3]
        return "*" not in prefix and "?" not in prefix and bool(prefix)
    return False


def validate_lattice(repo_root: Path) -> list[str]:
    errors: list[str] = []
    manifest_path = repo_root.resolve() / ".repolattice" / "lattice.toml"
    if not manifest_path.is_file():
        return [f"Missing manifest: {manifest_path}"]
    try:
        cfg = load_lattice(repo_root)
    except Exception as exc:
        return [f"Invalid .repolattice/lattice.toml: {exc}"]

    if not cfg.modules:
        errors.append(".repolattice/lattice.toml defines zero modules.")
        return errors

    mod_map: dict[str, ModuleSpec] = {}
    views: set[str] = set()
    for mod in cfg.modules:
        if not mod.id:
            errors.append("Every module in .repolattice/lattice.toml requires a non-empty `id`.")
            continue
        if mod.id in mod_map:
            errors.append(f"Duplicate module id `{mod.id}` in .repolattice/lattice.toml.")
        mod_map[mod.id] = mod
        views.add(mod.view)
        if not mod.globs:
            errors.append(f"Module `{mod.id}` defines no file globs.")
        for g in mod.globs:
            if "*" not in g and "?" not in g:
                target = cfg.repo_root / g
                if not target.exists():
                    errors.append(f"Module `{mod.id}` references missing path `{g}` in .repolattice/lattice.toml.")
            if cfg.constraints.align_to_directories and not _is_directory_glob(g):
                errors.append(
                    f"Module `{mod.id}` glob `{g}` violates `align_to_directories = true` (use `<dir>/**` or `**`)."
                )

        doc_path = cfg.repo_root / mod.doc_rel_path()
        if not doc_path.is_file():
            errors.append(f"Module `{mod.id}` documentation file `{mod.doc_rel_path()}` does not exist.")
        else:
            lines = doc_path.read_text(encoding="utf-8").splitlines()
            if not any(line.strip() for line in lines):
                errors.append(f"Module `{mod.id}` documentation file `{mod.doc_rel_path()}` is empty.")
            if len(lines) > cfg.constraints.max_doc_lines:
                errors.append(
                    f"Module `{mod.id}` documentation `{mod.doc_rel_path()}` has {len(lines)} lines "
                    f"(exceeds `max_doc_lines = {cfg.constraints.max_doc_lines}`)."
                )

    if len(views) > cfg.constraints.max_views:
        errors.append(
            f"Manifest uses {len(views)} distinct views {sorted(views)}, exceeding `max_views = {cfg.constraints.max_views}`."
        )

    tracked = list_tracked_files(cfg)
    by_mod, by_file = resolve_modules(cfg, tracked)

    for mod in cfg.modules:
        if mod.id in by_mod and not by_mod[mod.id]:
            errors.append(f"Module `{mod.id}` matches zero tracked files.")
        if mod.parent:
            if mod.parent not in mod_map:
                errors.append(f"Module `{mod.id}` references unknown parent `{mod.parent}`.")
            else:
                parent_mod = mod_map[mod.parent]
                if parent_mod.view != mod.view:
                    errors.append(
                        f"Module `{mod.id}` (view `{mod.view}`) must share view `{parent_mod.view}` with parent `{mod.parent}`."
                    )
                seen = {mod.id}
                cur = mod.parent
                while cur and cur in mod_map:
                    if cur in seen:
                        errors.append(f"Cycle detected in parent chain starting at module `{mod.id}`.")
                        break
                    seen.add(cur)
                    cur = mod_map[cur].parent
                extra = by_mod[mod.id] - by_mod[mod.parent]
                if extra:
                    sample = ", ".join(sorted(extra)[:3])
                    errors.append(
                        f"Module `{mod.id}` matches files outside its parent `{mod.parent}` (e.g. {sample})."
                    )

    if cfg.constraints.disjoint_within_view:
        siblings_by_group: dict[tuple[str, str], list[ModuleSpec]] = {}
        for mod in cfg.modules:
            siblings_by_group.setdefault((mod.view, mod.parent), []).append(mod)
        for (view, parent), group in siblings_by_group.items():
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    overlap = by_mod[group[i].id] & by_mod[group[j].id]
                    if overlap:
                        sample = ", ".join(sorted(overlap)[:3])
                        scope = f"parent `{parent}`" if parent else "root"
                        errors.append(
                            f"Sibling modules `{group[i].id}` and `{group[j].id}` in view `{view}` ({scope}) "
                            f"overlap on {len(overlap)} file(s) (e.g. {sample}), violating `disjoint_within_view = true`."
                        )

    if cfg.constraints.require_full_coverage:
        uncovered = [f for f, mods in by_file.items() if not mods]
        if uncovered:
            sample = ", ".join(uncovered[:5])
            errors.append(
                f"{len(uncovered)} tracked file(s) are not covered by any module in .repolattice/lattice.toml "
                f"(e.g. {sample})."
            )

    for f, mods in by_file.items():
        if len(mods) > cfg.constraints.max_modules_per_file:
            ids = ", ".join(m.id for m in mods)
            errors.append(
                f"File `{f}` belongs to {len(mods)} modules ({ids}), exceeding "
                f"`max_modules_per_file = {cfg.constraints.max_modules_per_file}`."
            )

    return errors
