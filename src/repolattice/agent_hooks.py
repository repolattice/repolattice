# Purpose and design:
#   Implements lifecycle hooks (`PostToolUse`, `PreInvocation`, `Stop`) and plugin installation
#   for coding agent environments without invoking any external model or requiring the editing
#   agent to call a CLI tool.
#   - On file read (`PostToolUse` -> `PreInvocation`), the hook records newly accessed source
#     files and injects a single deduplicated line naming the repository-relative paths of any
#     associated `.repolattice/docs/*.md` files that have not yet been read in the session.
#   - When the agent reads a module doc via its own file-reading tool, `PostToolUse` marks that
#     doc as read so subsequent accesses to sibling files emit zero redundant reminders.
#   - When the agent finishes a turn (`Stop` with `terminationReason == "NO_TOOL_CALL"`), the
#     hook checks structural validity and prompts at most once per modified-file content hash
#     for any affected module whose documentation was not updated during the turn.
#
# Public components:
#   - READ_TOOLS: `set[str]`
#     Tool names treated as read or search operations (`"read_file"`, `"view_file"`,
#     `"view_file_outline"`, `"view_code_item"`, `"grep_search"`, `"find_by_name"`,
#     `"list_dir"`, `"run_command"`).
#     Example: `"run_command" in READ_TOOLS`
#
#   - WRITE_TOOLS: `set[str]`
#     Tool names treated as file-modification operations (`"edit_file"`, `"write_file"`,
#     `"replace_file_content"`, `"multi_replace_file_content"`).
#     Example: `"edit_file" in WRITE_TOOLS`
#
#   - PATH_KEYS: `tuple[str, ...]`
#     Structured tool-argument keys inspected for target file or directory paths.
#     Example: `for k in PATH_KEYS: ...`
#
#   - handle_post_tool_use(payload: dict, state_dir: Path | None = None) -> dict
#     Processes a `PostToolUse` JSON payload, updates per-conversation read/edit tracking state
#     for repositories containing `.repolattice/lattice.toml`, and returns `{}`.
#     Example: `res = handle_post_tool_use(json.loads(sys.stdin.read()))`
#
#   - handle_pre_invocation(payload: dict, state_dir: Path | None = None) -> dict
#     Processes a `PreInvocation` JSON payload and returns an `injectSteps` `systemMessage`
#     listing unread `.repolattice/docs/*.md` file paths for newly accessed modules, or `{}`
#     when nothing new needs to be surfaced.
#     Example: `res = handle_pre_invocation(payload)`
#
#   - handle_stop(payload: dict, state_dir: Path | None = None) -> dict
#     Processes a `Stop` JSON payload and returns `{"decision": "continue", "reason": "..."}`
#     at most once per edit state when structural constraints fail or modified modules have
#     unverified documentation, or `{"decision": "stop"}` otherwise.
#     Example: `res = handle_stop(payload)`
#
#   - install_plugin(target_dir: Path, python_executable: str | None = None) -> Path
#     Copies the bundled RepoLattice plugin manifest, lifecycle `hooks.json` (wired to
#     `python_executable`), and initialization `SKILL.md` into `target_dir`.
#     Example: `install_plugin(Path(".agents/plugins/repolattice"))`

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from repolattice.schema import (
    LatticeConfig,
    ModuleSpec,
    find_repo_root,
    glob_matches,
    load_lattice,
    resolve_modules,
    validate_lattice,
)

READ_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "grep_search",
    "find_by_name",
    "list_dir",
    "run_command",
}
WRITE_TOOLS = {"edit_file", "write_file", "replace_file_content", "multi_replace_file_content"}
PATH_KEYS = ("Path", "path", "file_path", "TargetFile", "SearchPath", "SearchDirectory", "DirectoryPath")


def _resolve_workspace_root(payload: dict) -> Path | None:
    candidates: list[str] = []
    if payload.get("cwd"):
        candidates.append(str(payload["cwd"]))
    for wp in payload.get("workspacePaths") or []:
        candidates.append(str(wp))
    for raw in candidates:
        p = Path(raw)
        if p.exists():
            found = find_repo_root(p)
            if found is not None:
                return found
    return None


def _state_file(payload: dict, state_dir: Path | None) -> Path:
    conv_id = str(payload.get("conversationId") or "default")
    safe_id = "".join(ch for ch in conv_id if ch.isalnum() or ch in {"-", "_"}) or "default"
    if state_dir is not None:
        base = state_dir
    elif os.environ.get("PLUGIN_DATA"):
        base = Path(os.environ["PLUGIN_DATA"]) / "sessions"
    elif payload.get("artifactDirectoryPath"):
        base = Path(str(payload["artifactDirectoryPath"])) / "scratch" / "repolattice"
    else:
        base = Path("/tmp") / f"repolattice-{os.getuid()}"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{safe_id}.json"


def _git_dirty_status(repo_root: Path) -> tuple[set[str], set[str]]:
    git_dir = repo_root / ".git"
    if not git_dir.exists():
        return set(), set()
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "-uall"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return set(), set()
    all_dirty: set[str] = set()
    structural_changes: set[str] = set()
    for line in proc.stdout.splitlines():
        if len(line) > 3:
            code = line[:2]
            entry = line[3:].strip()
            if " -> " in entry:
                entry = entry.split(" -> ", 1)[1].strip()
            rel = entry.strip('"').replace("\\", "/")
            all_dirty.add(rel)
            if any(ch in code for ch in ("?", "A", "D", "R")):
                structural_changes.add(rel)
    return all_dirty, structural_changes


def _git_dirty_files(repo_root: Path) -> set[str]:
    dirty, _ = _git_dirty_status(repo_root)
    return dirty


def _load_state(path: Path, repo_root: Path) -> dict:
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "read_docs": [],
        "notified_docs": [],
        "pending_docs": [],
        "edited_files": [],
        "edited_docs": [],
        "baseline_dirty": sorted(_git_dirty_files(repo_root)),
        "prompted_stop_sigs": {},
        "last_violation_sig": "",
    }


def _save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _extract_targets(args: dict, repo_root: Path, tool_name: str) -> tuple[list[str], list[str]]:
    raw_paths: list[str] = []
    for key in PATH_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            raw_paths.append(val.strip())
    for list_key in ("Paths", "paths", "SearchPaths"):
        val = args.get(list_key)
        if isinstance(val, list):
            raw_paths.extend(str(x).strip() for x in val if isinstance(x, str) and x.strip())

    if tool_name == "run_command":
        cmd = args.get("CommandLine") or args.get("command") or ""
        if isinstance(cmd, str) and cmd.strip():
            try:
                tokens = shlex.split(cmd)
            except ValueError:
                tokens = cmd.split()
            for tok in tokens:
                cleaned = tok.strip("\"'();,&|")
                if not cleaned or cleaned.startswith("-"):
                    continue
                if ":" in cleaned and not Path(cleaned).exists():
                    cleaned = cleaned.split(":", 1)[0]
                if "/" in cleaned or cleaned.endswith((".py", ".rs", ".ts", ".js", ".md", ".toml")):
                    raw_paths.append(cleaned)

    rel_files: list[str] = []
    rel_dirs: list[str] = []
    for raw in raw_paths:
        p = Path(raw)
        resolved = p.resolve() if p.is_absolute() else (repo_root / p).resolve()
        if resolved == repo_root or repo_root in resolved.parents:
            if resolved.is_file():
                rel = resolved.relative_to(repo_root).as_posix()
                if rel not in rel_files:
                    rel_files.append(rel)
            elif resolved.is_dir() and resolved != repo_root:
                rel_d = resolved.relative_to(repo_root).as_posix()
                if rel_d not in rel_dirs:
                    rel_dirs.append(rel_d)
    return rel_files, rel_dirs


def _with_ancestors(mods: list[ModuleSpec], mod_map: dict[str, ModuleSpec]) -> list[ModuleSpec]:
    parent_ids: set[str] = set()
    for mod in mods:
        cur = mod_map.get(mod.parent) if mod.parent else None
        while cur is not None:
            parent_ids.add(cur.id)
            cur = mod_map.get(cur.parent) if cur.parent else None

    primary: list[ModuleSpec] = []
    deferred: list[ModuleSpec] = []
    seen: set[str] = set()
    for mod in mods:
        if mod.id in seen:
            continue
        seen.add(mod.id)
        if mod.id in parent_ids or not mod.sync_on_write:
            deferred.append(mod)
        else:
            primary.append(mod)
    for mod in mods:
        cur = mod_map.get(mod.parent) if mod.parent else None
        while cur is not None:
            if cur.id not in seen:
                seen.add(cur.id)
                deferred.append(cur)
            cur = mod_map.get(cur.parent) if cur.parent else None
    return primary + deferred


def _resolve_directory_modules(cfg: LatticeConfig, rel_dir: str) -> list[ModuleSpec]:
    sample_files: list[str] = []
    target_dir = cfg.repo_root / rel_dir
    for dirpath, dirnames, filenames in os.walk(target_dir):
        dirnames[:] = [
            d for d in dirnames
            if d not in {".git", ".repolattice", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
        ]
        for fname in filenames:
            rel = (Path(dirpath) / fname).relative_to(cfg.repo_root).as_posix()
            if any(glob_matches(rel, pat) for pat in cfg.tracked_globs):
                if not any(glob_matches(rel, ex) for ex in cfg.exclude_globs):
                    sample_files.append(rel)
                    if len(sample_files) >= 48:
                        break
        if len(sample_files) >= 48:
            break
    if not sample_files:
        return []
    _, by_file = resolve_modules(cfg, sample_files)
    found: list[ModuleSpec] = []
    seen: set[str] = set()
    for f in sample_files:
        for mod in by_file.get(f, []):
            if mod.id not in seen:
                seen.add(mod.id)
                found.append(mod)
    if len(found) > cfg.constraints.max_modules_per_file + 2:
        return []
    return found


def _files_content_sig(repo_root: Path, rel_paths: list[str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(rel_paths):
        h.update(rel.encode("utf-8"))
        fp = repo_root / rel
        if fp.is_file():
            h.update(fp.read_bytes())
        else:
            h.update(b"<deleted>")
    return h.hexdigest()[:16]


def handle_post_tool_use(payload: dict, state_dir: Path | None = None) -> dict:
    repo_root = _resolve_workspace_root(payload)
    if repo_root is None:
        return {}
    if payload.get("error"):
        return {}

    tool = payload.get("toolCall") or {}
    tool_name = str(tool.get("name") or "").lower()
    args = tool.get("args") or {}
    if not isinstance(args, dict):
        return {}

    sfile = _state_file(payload, state_dir)
    state = _load_state(sfile, repo_root)
    rel_paths, rel_dirs = _extract_targets(args, repo_root, tool_name)
    if not rel_paths and not rel_dirs:
        _save_state(sfile, state)
        return {}

    try:
        cfg = load_lattice(repo_root)
    except Exception:
        return {}

    mod_map = {m.id: m for m in cfg.modules}
    doc_paths = {m.doc_rel_path(): m for m in cfg.modules}
    read_docs = set(state["read_docs"])
    notified_docs = set(state["notified_docs"])
    pending_docs: list[dict[str, str]] = list(state["pending_docs"])
    pending_ids = {item["doc"] for item in pending_docs}
    edited_files = set(state["edited_files"])
    edited_docs = set(state["edited_docs"])

    source_touches: list[str] = []
    for rel in rel_paths:
        if rel in doc_paths:
            read_docs.add(rel)
            pending_docs = [item for item in pending_docs if item["doc"] != rel]
            if tool_name in WRITE_TOOLS:
                edited_docs.add(rel)
        elif not rel.startswith(".repolattice/"):
            source_touches.append(rel)
            if tool_name in WRITE_TOOLS:
                edited_files.add(rel)

    matched_mods: list[ModuleSpec] = []
    if source_touches and tool_name in (READ_TOOLS | WRITE_TOOLS):
        _, by_file = resolve_modules(cfg, source_touches)
        for rel in source_touches:
            matched_mods.extend(by_file.get(rel, []))
    if rel_dirs and tool_name in READ_TOOLS:
        for rel_d in rel_dirs:
            if not rel_d.startswith(".repolattice"):
                matched_mods.extend(_resolve_directory_modules(cfg, rel_d))

    for mod in _with_ancestors(matched_mods, mod_map):
        dpath = mod.doc_rel_path()
        if dpath not in read_docs and dpath not in notified_docs and dpath not in pending_ids:
            pending_docs.append({"id": mod.id, "name": mod.name, "doc": dpath})
            pending_ids.add(dpath)

    state["read_docs"] = sorted(read_docs)
    state["notified_docs"] = sorted(notified_docs)
    state["pending_docs"] = pending_docs
    state["edited_files"] = sorted(edited_files)
    state["edited_docs"] = sorted(edited_docs)
    _save_state(sfile, state)
    return {}


def handle_pre_invocation(payload: dict, state_dir: Path | None = None) -> dict:
    repo_root = _resolve_workspace_root(payload)
    if repo_root is None:
        return {}

    sfile = _state_file(payload, state_dir)
    if not sfile.is_file():
        return {}
    state = _load_state(sfile, repo_root)
    pending = state.get("pending_docs") or []
    if not pending:
        return {}

    read_docs = set(state["read_docs"])
    to_announce = [item for item in pending if item["doc"] not in read_docs]
    state["pending_docs"] = []
    if not to_announce:
        _save_state(sfile, state)
        return {}

    notified = set(state["notified_docs"])
    parts: list[str] = []
    for item in to_announce:
        notified.add(item["doc"])
        parts.append(f"{item['doc']} ({item['name']})")
    state["notified_docs"] = sorted(notified)
    _save_state(sfile, state)

    msg = (
        "[repolattice] Accessed file(s) belong to module(s) with unread documentation: "
        + ", ".join(parts)
        + ". Read those file path(s) before relying on cross-file assumptions."
    )
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": msg}}],
        "terminationBehavior": "",
    }


def handle_stop(payload: dict, state_dir: Path | None = None) -> dict:
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {"decision": "stop"}
    repo_root = _resolve_workspace_root(payload)
    if repo_root is None:
        return {"decision": "stop"}

    sfile = _state_file(payload, state_dir)
    state = _load_state(sfile, repo_root)

    baseline_dirty = set(state.get("baseline_dirty") or [])
    all_dirty, structural_dirty = _git_dirty_status(repo_root)
    current_dirty = all_dirty - baseline_dirty
    new_structural = structural_dirty - baseline_dirty
    session_edits = sorted(
        f for f in (set(state.get("edited_files") or []) | current_dirty)
        if not f.startswith(".repolattice/")
    )
    session_doc_edits = set(state.get("edited_docs") or []) | {
        f for f in current_dirty if f.startswith(".repolattice/")
    }

    if not session_edits and not session_doc_edits:
        return {"decision": "stop"}

    if session_doc_edits or new_structural:
        errors = validate_lattice(repo_root)
        if errors:
            err_text = "; ".join(errors[:3])
            err_sig = hashlib.sha256(err_text.encode("utf-8")).hexdigest()[:16]
            if state.get("last_violation_sig") != err_sig:
                state["last_violation_sig"] = err_sig
                _save_state(sfile, state)
                return {
                    "decision": "continue",
                    "reason": (
                        f"[repolattice] Module structure constraint check failed: {err_text} "
                        "Please update .repolattice/lattice.toml or the affected module doc file."
                    ),
                }
            return {"decision": "stop"}

    if not session_edits:
        return {"decision": "stop"}

    cfg = load_lattice(repo_root)
    _, by_file = resolve_modules(cfg, session_edits)
    mod_touched_files: dict[str, list[str]] = {}
    mod_lookup = {m.id: m for m in cfg.modules}
    for f in session_edits:
        for mod in by_file.get(f, []):
            if not mod.sync_on_write:
                continue
            mod_touched_files.setdefault(mod.id, []).append(f)

    prompted_sigs: dict[str, str] = dict(state.get("prompted_stop_sigs") or {})
    due_modules: list[str] = []
    for mod_id, touched in sorted(mod_touched_files.items()):
        mod = mod_lookup[mod_id]
        doc_rel = mod.doc_rel_path()
        sig = _files_content_sig(repo_root, touched)
        if doc_rel in session_doc_edits:
            prompted_sigs[mod_id] = sig
            continue
        if prompted_sigs.get(mod_id) != sig:
            prompted_sigs[mod_id] = sig
            due_modules.append(f"{doc_rel} ({mod.name})")

    state["prompted_stop_sigs"] = prompted_sigs
    _save_state(sfile, state)

    if not due_modules:
        return {"decision": "stop"}

    return {
        "decision": "continue",
        "reason": (
            "[repolattice] Modified source files belong to module(s): "
            + ", ".join(due_modules)
            + ". Check those documentation file(s) to verify whether your changes altered any "
            "cross-file contracts; edit them if needed, or finish if they remain accurate."
        ),
    }


def install_plugin(target_dir: Path, python_executable: str | None = None) -> Path:
    assets_dir = Path(__file__).resolve().parent / "plugin_assets"
    target_dir = target_dir.resolve()
    if target_dir.exists():
        shutil.rmtree(target_dir)
    shutil.copytree(assets_dir, target_dir)

    py = python_executable or sys.executable
    cmd_prefix = f'"{py}" -m repolattice.cli hook'
    hooks_cfg = {
        "repolattice": {
            "PostToolUse": [
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": f"{cmd_prefix} post-tool", "timeout": 30}],
                }
            ],
            "PreInvocation": [
                {"type": "command", "command": f"{cmd_prefix} pre-invocation", "timeout": 30}
            ],
            "Stop": [
                {"type": "command", "command": f"{cmd_prefix} stop", "timeout": 30}
            ],
        }
    }
    (target_dir / "hooks.json").write_text(json.dumps(hooks_cfg, indent=2) + "\n", encoding="utf-8")
    return target_dir
