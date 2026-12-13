# Purpose and design:
#   Provides a zero-inference static repository analyzer (`bootstrap_static`) that initializes
#   a validated `.repolattice/` multi-view decomposition directly from source ASTs, import
#   graphs, and repository test/guardrail files without invoking any external model.
#   - Discovers package directories to populate the structural `subsystem` view (marking the
#     root overview card `sync_on_write = false` so edits to leaf packages avoid root churn).
#   - Mines one-way zero-edge import layering boundaries between sibling packages.
#   - Detects cross-directory near-duplicate lockstep functions via normalized AST parameter
#     and string-literal overlap.
#   - Reverse-indexes policy and guardrail test modules plus `pyproject.toml` warning settings
#     into an orthogonal `invariants` view card.
#
# Public components:
#   - GUARDRAIL_KEYWORDS: `tuple[str, ...]`
#     Filename keywords identifying repository-wide policy, coverage, layering, and contract
#     guardrail test files during static reverse indexing.
#     Example: `"ratchet" in GUARDRAIL_KEYWORDS`
#
#   - StaticAnalysis: `@dataclass(frozen=True)`
#     Fields: `src_prefix: str`, `pkg_name: str`, `subsystems: tuple[tuple[str, str, int], ...]`,
#     `layer_boundaries: tuple[str, ...]`, `lockstep_pairs: tuple[tuple[str, str, str, str, float], ...]`,
#     `guard_tests: tuple[tuple[str, str], ...]`, `pyproject_notes: tuple[str, ...]`.
#     Principle: Immutable snapshot of zero-inference static findings for a repository.
#     Example: `analysis = analyze_repository(Path("/repo"))`
#
#   - analyze_repository(repo_root: Path, src_dir: str | None = None, max_subsystems: int = 24) -> StaticAnalysis
#     Scans tracked Python files under `repo_root`, extracting subpackages, one-way import
#     layering boundaries, cross-directory lockstep function pairs, guardrail tests, and
#     `pyproject.toml` warning rules.
#     Example: `info = analyze_repository(Path("/repo"))`
#
#   - bootstrap_static(repo_root: Path, src_dir: str | None = None, preset: str = "multi-view",
#       install_git: bool = True, max_subsystems: int = 24, overwrite: bool = False) -> Path
#     Runs `analyze_repository` and writes a validated `.repolattice/lattice.toml` manifest and
#     concise `.repolattice/docs/*.md` cards (plus optional Git `pre-commit` hook), returning the
#     manifest path.
#     Example: `manifest = bootstrap_static(Path("/repo"))`

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess

from repolattice.git_hook import install_git_hook
from repolattice.schema import PRESETS, validate_lattice

GUARDRAIL_KEYWORDS: tuple[str, ...] = (
    "ratchet",
    "pre_publish",
    "docs_coverage",
    "namespace",
    "append_only",
    "capability_spec",
    "type_discipline",
    "ci_coverage",
    "import_smoke",
    "boundary",
    "contract",
)

_IGNORED_DIRS = {
    ".git",
    ".repolattice",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
    "build",
    "dist",
    "tests",
    "test",
    "docs",
    "scripts",
}


@dataclass(frozen=True)
class StaticAnalysis:
    src_prefix: str
    pkg_name: str
    subsystems: tuple[tuple[str, str, int], ...]
    layer_boundaries: tuple[str, ...]
    lockstep_pairs: tuple[tuple[str, str, str, str, float], ...]
    guard_tests: tuple[tuple[str, str], ...]
    pyproject_notes: tuple[str, ...]


def _list_repo_files(repo_root: Path) -> list[str]:
    if (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            return sorted(
                raw.decode("utf-8", errors="replace").replace("\\", "/")
                for raw in proc.stdout.split(b"\x00")
                if raw
            )
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in {".git", ".repolattice", "__pycache__", ".venv", "venv", "node_modules"}]
        for fname in filenames:
            found.append((Path(dirpath) / fname).relative_to(repo_root).as_posix())
    return sorted(found)


def _detect_source_root(repo_root: Path, all_files: list[str], src_dir: str | None) -> tuple[str, str]:
    if src_dir:
        clean = src_dir.replace("\\", "/").strip("/")
        pkg = clean.split("/")[-1]
        return clean, pkg

    py_files = [f for f in all_files if f.endswith(".py") and not f.startswith(("tests/", "test/", "docs/"))]
    counts: dict[str, int] = defaultdict(int)
    for rel in py_files:
        parts = rel.split("/")
        if len(parts) >= 3 and parts[0] in {"src", "python"}:
            counts[f"{parts[0]}/{parts[1]}"] += 1
        elif len(parts) >= 2 and parts[0] not in _IGNORED_DIRS:
            counts[parts[0]] += 1
    if not counts:
        return ".", repo_root.name.replace("-", "_")
    best = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return best, best.split("/")[-1]


def _parse_module_ast(py_path: Path) -> tuple[set[str], list[tuple[str, set[str], set[str]]]]:
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return set(), []

    imports: set[str] = set()
    funcs: list[tuple[str, set[str], set[str]]] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            if end_ln - node.lineno < 12:
                continue
            args = {a.arg for a in node.args.args + node.args.kwonlyargs}
            lits = {
                c.value
                for c in ast.walk(node)
                if isinstance(c, ast.Constant) and isinstance(c.value, str) and 2 <= len(c.value) <= 32
            }
            if len(lits) >= 3:
                funcs.append((node.name, args, lits))
    return imports, funcs


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return slug[:48] or "module"


def analyze_repository(
    repo_root: Path,
    src_dir: str | None = None,
    max_subsystems: int = 24,
) -> StaticAnalysis:
    root = repo_root.resolve()
    all_files = _list_repo_files(root)
    src_prefix, pkg_name = _detect_source_root(root, all_files, src_dir)
    prefix_slash = "" if src_prefix == "." else f"{src_prefix}/"

    subpkg_files: dict[str, list[str]] = defaultdict(list)
    subpkg_imports: dict[str, set[str]] = defaultdict(set)
    func_records: list[tuple[str, str, str, set[str], set[str]]] = []

    for rel in all_files:
        if not rel.endswith(".py"):
            continue
        if prefix_slash and not rel.startswith(prefix_slash):
            continue
        if not prefix_slash and rel.startswith(("tests/", "test/", "docs/")):
            continue
        inner = rel[len(prefix_slash) :] if prefix_slash else rel
        parts = inner.split("/")
        if len(parts) < 2:
            continue
        sub = parts[0]
        if sub in _IGNORED_DIRS:
            continue
        subpkg_files[sub].append(rel)
        fp = root / rel
        if fp.is_file():
            imps, funcs = _parse_module_ast(fp)
            subpkg_imports[sub].update(imps)
            for fn_name, args, lits in funcs:
                func_records.append((sub, rel, fn_name, args, lits))

    ranked_subs = sorted(subpkg_files.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:max_subsystems]
    subsystems = tuple(
        (_slugify(f"sub_{sub}"), f"{prefix_slash}{sub}/**", len(files))
        for sub, files in ranked_subs
    )
    top_sub_names = [sub for sub, _ in ranked_subs]

    layer_boundaries: list[str] = []
    for sub_a in top_sub_names:
        pref_a = f"{pkg_name}.{sub_a}"
        for sub_b in top_sub_names:
            if sub_a == sub_b:
                continue
            pref_b = f"{pkg_name}.{sub_b}"
            a_imports_b = any(imp == pref_b or imp.startswith(pref_b + ".") for imp in subpkg_imports[sub_a])
            b_imports_a = any(imp == pref_a or imp.startswith(pref_a + ".") for imp in subpkg_imports[sub_b])
            if (not a_imports_b) and b_imports_a:
                layer_boundaries.append(
                    f"One-way layering boundary: `{pref_a}` has 0 top-level imports from `{pref_b}` "
                    f"(while `{pref_b}` imports `{pref_a}`); keep `{pref_a}` decoupled from `{pref_b}`."
                )

    lockstep_pairs: list[tuple[str, str, str, str, float]] = []
    for i in range(len(func_records)):
        s1, r1, n1, a1, l1 = func_records[i]
        for j in range(i + 1, len(func_records)):
            s2, r2, n2, a2, l2 = func_records[j]
            if s1 == s2:
                continue
            lit_sim = _jaccard(l1, l2)
            arg_sim = _jaccard(a1, a2)
            if lit_sim >= 0.45 and arg_sim >= 0.40:
                score = round(0.6 * lit_sim + 0.4 * arg_sim, 2)
                lockstep_pairs.append((r1, n1, r2, n2, score))
    lockstep_pairs.sort(key=lambda item: (-item[4], item[0], item[2]))

    scored_guards: list[tuple[int, str, str]] = []
    for rel in all_files:
        if not rel.endswith(".py") or not rel.startswith(("tests/", "test/")):
            continue
        low = rel.lower()
        kw_hits = sum(1 for kw in GUARDRAIL_KEYWORDS if kw in low)
        is_root_conftest = rel in {"tests/conftest.py", "test/conftest.py"}
        if kw_hits == 0 and not is_root_conftest:
            continue
        fp = root / rel
        if not fp.is_file():
            continue
        head = fp.read_text(encoding="utf-8", errors="ignore")[:3000]
        if is_root_conftest and "autouse=True" not in head:
            continue
        summary = "Repository policy / guardrail test"
        try:
            doc = ast.get_docstring(ast.parse(head)) or ""
            if doc.strip():
                summary = doc.strip().splitlines()[0][:160]
        except SyntaxError:
            pass
        score = kw_hits * 2 + (2 if is_root_conftest else 0) + (1 if pkg_name in head else 0)
        scored_guards.append((score, rel, summary))
    scored_guards.sort(key=lambda item: (-item[0], item[1]))
    guard_tests = tuple((rel, summary) for _, rel, summary in scored_guards[:8])

    pyproject_notes: list[str] = []
    pyproj = root / "pyproject.toml"
    if pyproj.is_file():
        ptxt = pyproj.read_text(encoding="utf-8", errors="ignore")
        if 'filterwarnings = ["error"]' in ptxt or "filterwarnings = ['error']" in ptxt:
            pyproject_notes.append("`pyproject.toml` treats warnings as errors (`filterwarnings = ['error']`).")

    return StaticAnalysis(
        src_prefix=src_prefix,
        pkg_name=pkg_name,
        subsystems=subsystems,
        layer_boundaries=tuple(layer_boundaries[:8]),
        lockstep_pairs=tuple(lockstep_pairs[:6]),
        guard_tests=guard_tests,
        pyproject_notes=tuple(pyproject_notes),
    )


def bootstrap_static(
    repo_root: Path,
    src_dir: str | None = None,
    preset: str = "multi-view",
    install_git: bool = True,
    max_subsystems: int = 24,
    overwrite: bool = False,
) -> Path:
    if preset not in PRESETS:
        raise ValueError(f"Unknown preset `{preset}`; choose from {sorted(PRESETS)}")
    root = repo_root.resolve()
    rl_dir = root / ".repolattice"
    docs_dir = rl_dir / "docs"
    manifest = rl_dir / "lattice.toml"
    if manifest.exists() and not overwrite:
        raise FileExistsError(f"Manifest already exists: {manifest}")

    analysis = analyze_repository(root, src_dir=src_dir, max_subsystems=max_subsystems)
    docs_dir.mkdir(parents=True, exist_ok=True)

    tracked_glob = f"{analysis.src_prefix}/**/*.py" if analysis.src_prefix != "." else "**/*.py"
    root_glob = f"{analysis.src_prefix}/**" if analysis.src_prefix != "." else "**"
    p = PRESETS[preset]
    b = lambda v: "true" if v else "false"

    lines = [
        "[lattice]",
        f"tracked_globs = {json.dumps([tracked_glob])}",
        'exclude_globs = ["tests/**", "test/**", "**/__pycache__/**"]',
        "",
        "[constraints]",
        f"require_full_coverage = {b(bool(p['require_full_coverage']))}",
        f"align_to_directories = {b(bool(p['align_to_directories']))}",
        f"disjoint_within_view = {b(bool(p['disjoint_within_view']))}",
        f"max_views = {int(p['max_views'])}",
        f"max_modules_per_file = {int(p['max_modules_per_file'])}",
        f"max_doc_lines = {int(p['max_doc_lines'])}",
        "",
    ]

    root_doc_lines = [
        f"# Repository Architecture Overview (`{analysis.pkg_name}`)",
        f"- Source root: `{analysis.src_prefix}` ({len(analysis.subsystems)} indexed top-level subsystems).",
    ]
    for note in analysis.pyproject_notes:
        root_doc_lines.append(f"- {note}")
    for bound in analysis.layer_boundaries[:4]:
        root_doc_lines.append(f"- {bound}")
    (docs_dir / "root.md").write_text("\n".join(root_doc_lines) + "\n", encoding="utf-8")

    lines.extend(
        [
            "[[modules]]",
            'id = "root"',
            'name = "Repository Architecture Root"',
            'view = "subsystem"',
            'parent = ""',
            f"globs = {json.dumps([root_glob])}",
            'doc = "docs/root.md"',
            "sync_on_write = false",
            "",
        ]
    )

    all_sub_globs: list[str] = []
    for mod_id, glob_pat, file_count in analysis.subsystems:
        all_sub_globs.append(glob_pat)
        doc_rel = f"docs/{mod_id}.md"
        card = [
            f"# Subsystem `{glob_pat.removesuffix('/**')}`",
            f"- Tracked Python files: {file_count}.",
            "- Update this card when changing public interfaces, dependency boundaries, or cross-file contracts.",
        ]
        (rl_dir / doc_rel).write_text("\n".join(card) + "\n", encoding="utf-8")
        lines.extend(
            [
                "[[modules]]",
                f"id = {json.dumps(mod_id)}",
                f"name = {json.dumps('Subsystem ' + glob_pat.removesuffix('/**'))}",
                'view = "subsystem"',
                'parent = "root"',
                f"globs = {json.dumps([glob_pat])}",
                f"doc = {json.dumps(doc_rel)}",
                "sync_on_write = true",
                "",
            ]
        )

    if int(p["max_views"]) >= 2 and not bool(p["align_to_directories"]):
        inv_lines = ["# Cross-Module Static Invariants & Guardrails"]
        if analysis.layer_boundaries:
            inv_lines.append("## Static Import Layering Boundaries")
            for bound in analysis.layer_boundaries:
                inv_lines.append(f"- {bound}")
        if analysis.lockstep_pairs:
            inv_lines.append("## Cross-Directory Lockstep Functions (Keep Synchronized)")
            for r1, n1, r2, n2, sc in analysis.lockstep_pairs:
                inv_lines.append(f"- `{r1}::{n1}` <-> `{r2}::{n2}` (similarity={sc})")
        if analysis.guard_tests:
            inv_lines.append("## Enforced Policy & Guardrail Test Files")
            for tpath, summary in analysis.guard_tests:
                inv_lines.append(f"- `{tpath}`: {summary}")
        for note in analysis.pyproject_notes:
            inv_lines.append(f"- {note}")
        if len(inv_lines) > 1:
            (docs_dir / "static_invariants.md").write_text(
                "\n".join(inv_lines[: int(p["max_doc_lines"]) - 2]) + "\n",
                encoding="utf-8",
            )
            inv_globs = all_sub_globs if all_sub_globs else [root_glob]
            lines.extend(
                [
                    "[[modules]]",
                    'id = "static_invariants"',
                    'name = "Static Cross-Module Invariants & Guardrails"',
                    'view = "invariants"',
                    'parent = ""',
                    f"globs = {json.dumps(inv_globs)}",
                    'doc = "docs/static_invariants.md"',
                    "sync_on_write = true",
                    "",
                ]
            )

    manifest.write_text("\n".join(lines), encoding="utf-8")
    errors = validate_lattice(root)
    if errors:
        raise ValueError("Generated lattice failed validation: " + "; ".join(errors[:3]))
    if install_git and (root / ".git").exists():
        install_git_hook(root)
    return manifest
