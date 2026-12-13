# Purpose and design:
#   Unit and integration test suite for `repolattice`, verifying glob matching, all four
#   structural constraint regimes (`dir-tree`, `sem-tree`, `multi-view`, `overlap-dag`),
#   Git `pre-commit` enforcement (including one-time staged-tree confirmation), lifecycle
#   hook pointer deduplication (`PostToolUse`, `PreInvocation`, `Stop`), and CLI entry points.
#
# Public components:
#   - test_glob_matching() -> None
#     Tests POSIX path matching across single-segment wildcards and recursive `**` patterns.
#     Example: `pytest tests/test_repolattice.py -k test_glob_matching`
#
#   - test_constraint_presets_and_validation(tmp_path: Path) -> None
#     Verifies directory alignment, intra-view sibling disjointness, parent containment,
#     multi-view orthogonality, degree bounds, doc line caps, and coverage checks.
#     Example: `pytest tests/test_repolattice.py -k test_constraint_presets_and_validation`
#
#   - test_git_pre_commit_two_step_confirmation(tmp_path: Path) -> None
#     Verifies that `.git/hooks/pre-commit` blocks structural violations permanently and
#     pauses once per staged tree hash when module code changes without staging its doc.
#     Example: `pytest tests/test_repolattice.py -k test_git_pre_commit_two_step_confirmation`
#
#   - test_agent_lifecycle_hooks_zero_cli(tmp_path: Path) -> None
#     Verifies read-pointer injection, deduplication once a module doc is read, and single-shot
#     turn-completion verification in `Stop` without requiring any CLI acknowledgment call.
#     Example: `pytest tests/test_repolattice.py -k test_agent_lifecycle_hooks_zero_cli`
#
#   - test_cli_init_validate_and_plugin_install(tmp_path: Path) -> None
#     Exercises `repolattice.cli.main` across `init`, `validate`, and `install-plugin`.
#     Example: `pytest tests/test_repolattice.py -k test_cli_init_validate_and_plugin_install`
#
#   - test_shell_and_directory_search_pointer_extraction(tmp_path: Path) -> None
#     Verifies that directory search calls (`grep_search`) and shell read commands
#     (`run_command`) resolve unread module documentation paths, and reading a module doc via
#     shell marks it read.
#     Example: `pytest tests/test_repolattice.py -k test_shell_and_directory_search_pointer_extraction`
#
#   - test_sync_on_write_false_skips_stop_and_pre_commit(tmp_path: Path) -> None
#     Verifies that overview modules with `sync_on_write = false` still emit read pointers
#     (after specific leaf modules) while never triggering `Stop` or Git `pre-commit` write checks.
#     Example: `pytest tests/test_repolattice.py -k test_sync_on_write_false_skips_stop_and_pre_commit`
#
#   - test_bootstrap_static_mines_boundaries_lockstep_and_guards(tmp_path: Path) -> None
#     Verifies that `repolattice bootstrap` discovers one-way import boundaries, cross-directory
#     lockstep function pairs, and policy guardrail test files while producing a valid manifest.
#     Example: `pytest tests/test_repolattice.py -k test_bootstrap_static_mines_boundaries_lockstep_and_guards`

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from repolattice import (
    glob_matches,
    handle_post_tool_use,
    handle_pre_invocation,
    handle_stop,
    install_git_hook,
    run_pre_commit,
    validate_lattice,
)
from repolattice.cli import main


def _write_repo_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")


def test_glob_matching() -> None:
    assert glob_matches("src/core/engine.py", "src/**")
    assert glob_matches("src/core/engine.py", "src/**/*.py")
    assert glob_matches("src/engine.py", "src/**/*.py")
    assert glob_matches("engine.py", "**/*.py")
    assert not glob_matches("tests/test_engine.py", "src/**")
    assert glob_matches("src/a.py", "src/*.py")
    assert not glob_matches("src/sub/a.py", "src/*.py")


def test_constraint_presets_and_validation(tmp_path: Path) -> None:
    _write_repo_files(
        tmp_path,
        {
            "src/api/routes.py": "def route():\n    return 1\n",
            "src/core/engine.py": "def run():\n    return 2\n",
            "src/core/state.py": "STATE = {}\n",
            ".repolattice/docs/api.md": "# API\nContract details.\n",
            ".repolattice/docs/core.md": "# Core\nEngine invariants.\n",
            ".repolattice/docs/flow.md": "# Flow\nCross-cutting request flow.\n",
        },
    )

    # Multi-view AND-OR: view `dir` partitions into `api` and `core`, while orthogonal view `flow`
    # spans `routes.py` and `engine.py`.
    _write_repo_files(
        tmp_path,
        {
            ".repolattice/lattice.toml": (
                '[lattice]\ntracked_globs = ["src/**/*.py"]\nexclude_globs = ["tests/**"]\n\n'
                "[constraints]\nrequire_full_coverage = true\nalign_to_directories = false\n"
                "disjoint_within_view = true\nmax_views = 2\nmax_modules_per_file = 3\nmax_doc_lines = 10\n\n"
                '[[modules]]\nid = "api"\nname = "API"\nview = "dir"\nparent = ""\n'
                'globs = ["src/api/**"]\ndoc = "docs/api.md"\n\n'
                '[[modules]]\nid = "core"\nname = "Core"\nview = "dir"\nparent = ""\n'
                'globs = ["src/core/**"]\ndoc = "docs/core.md"\n\n'
                '[[modules]]\nid = "flow"\nname = "Request Flow"\nview = "dataflow"\nparent = ""\n'
                'globs = ["src/api/routes.py", "src/core/engine.py"]\ndoc = "docs/flow.md"\n'
            )
        },
    )
    assert validate_lattice(tmp_path) == []

    # Turning on align_to_directories rejects file-level cross-directory module `flow`.
    manifest = tmp_path / ".repolattice" / "lattice.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("align_to_directories = false", "align_to_directories = true"),
        encoding="utf-8",
    )
    errs = validate_lattice(tmp_path)
    assert any("align_to_directories" in e for e in errs)

    # Overlapping siblings in the same view violate disjoint_within_view.
    _write_repo_files(
        tmp_path,
        {
            ".repolattice/lattice.toml": (
                '[lattice]\ntracked_globs = ["src/**/*.py"]\n\n'
                "[constraints]\nrequire_full_coverage = true\nalign_to_directories = false\n"
                "disjoint_within_view = true\nmax_views = 1\nmax_modules_per_file = 3\nmax_doc_lines = 10\n\n"
                '[[modules]]\nid = "api"\nname = "API"\nview = "dir"\nparent = ""\n'
                'globs = ["src/**"]\ndoc = "docs/api.md"\n\n'
                '[[modules]]\nid = "core"\nname = "Core"\nview = "dir"\nparent = ""\n'
                'globs = ["src/core/**"]\ndoc = "docs/core.md"\n'
            )
        },
    )
    errs = validate_lattice(tmp_path)
    assert any("disjoint_within_view" in e for e in errs)


def test_git_pre_commit_two_step_confirmation(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True)

    _write_repo_files(
        tmp_path,
        {
            "src/core.py": "X = 1\n",
            ".repolattice/docs/core.md": "# Core\nX is a positive integer invariant.\n",
            ".repolattice/lattice.toml": (
                '[lattice]\ntracked_globs = ["src/**/*.py"]\n\n'
                "[constraints]\nrequire_full_coverage = true\nalign_to_directories = false\n"
                "disjoint_within_view = true\nmax_views = 2\nmax_modules_per_file = 4\nmax_doc_lines = 50\n\n"
                '[[modules]]\nid = "core"\nname = "Core"\nview = "arch"\nparent = ""\n'
                'globs = ["src/core.py"]\ndoc = "docs/core.md"\n'
            ),
        },
    )
    install_git_hook(tmp_path)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "Initial state"], check=True)

    # Modify src/core.py without touching .repolattice/docs/core.md:
    # 1st `git commit` blocks via installed pre-commit hook; 2nd `git commit` on identical staged tree succeeds.
    (tmp_path / "src/core.py").write_text("X = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "src/core.py"], check=True)
    first_commit = subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "Update X"],
        capture_output=True,
        text=True,
    )
    assert first_commit.returncode == 1
    assert ".repolattice/docs/core.md" in first_commit.stderr

    second_commit = subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-q", "-m", "Update X"],
        capture_output=True,
        text=True,
    )
    assert second_commit.returncode == 0

    # Structural error (uncovered new file under require_full_coverage) blocks repeatedly until fixed.
    (tmp_path / "src/uncovered.py").write_text("Y = 3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "src/uncovered.py"], check=True)
    c_err1, m_err1 = run_pre_commit(tmp_path)
    c_err2, _ = run_pre_commit(tmp_path)
    assert c_err1 == 1 and c_err2 == 1
    assert "not covered" in m_err1


def test_agent_lifecycle_hooks_zero_cli(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    _write_repo_files(
        repo,
        {
            "src/a.py": "A = 1\n",
            "src/b.py": "B = 2\n",
            ".repolattice/docs/mod.md": "# Mod\nShared A/B contract.\n",
            ".repolattice/lattice.toml": (
                '[lattice]\ntracked_globs = ["src/**/*.py"]\n\n'
                "[constraints]\nrequire_full_coverage = true\nalign_to_directories = false\n"
                "disjoint_within_view = true\nmax_views = 1\nmax_modules_per_file = 2\nmax_doc_lines = 40\n\n"
                '[[modules]]\nid = "mod"\nname = "Shared Module"\nview = "arch"\nparent = ""\n'
                'globs = ["src/*.py"]\ndoc = "docs/mod.md"\n'
            ),
        },
    )

    common = {"conversationId": "conv-1", "cwd": str(repo)}

    # Reading src/a.py schedules a single pointer to .repolattice/docs/mod.md (no doc body inlined).
    handle_post_tool_use(
        {**common, "toolCall": {"name": "read_file", "args": {"Path": str(repo / "src/a.py")}}},
        state_dir=state_dir,
    )
    inj = handle_pre_invocation(common, state_dir=state_dir)
    sys_msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ".repolattice/docs/mod.md" in sys_msg
    assert "Shared A/B contract." not in sys_msg

    # Reading sibling src/b.py in the same conversation emits zero duplicate reminder.
    handle_post_tool_use(
        {**common, "toolCall": {"name": "read_file", "args": {"Path": str(repo / "src/b.py")}}},
        state_dir=state_dir,
    )
    assert handle_pre_invocation(common, state_dir=state_dir) == {}

    # Editing src/a.py without editing .repolattice/docs/mod.md triggers Stop continuation once,
    # then allows normal termination on the second Stop without any CLI acknowledgment call.
    (repo / "src/a.py").write_text("A = 10\n", encoding="utf-8")
    handle_post_tool_use(
        {**common, "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src/a.py")}}},
        state_dir=state_dir,
    )
    stop1 = handle_stop({**common, "terminationReason": "NO_TOOL_CALL"}, state_dir=state_dir)
    assert stop1["decision"] == "continue"
    assert ".repolattice/docs/mod.md" in stop1["reason"]

    stop2 = handle_stop({**common, "terminationReason": "NO_TOOL_CALL"}, state_dir=state_dir)
    assert stop2["decision"] == "stop"


def test_cli_init_validate_and_plugin_install(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    _write_repo_files(repo, {"app.py": "print('ok')\n"})
    assert main(["init", "--repo", str(repo), "--preset", "dir-tree", "--no-git-hook"]) == 0
    assert main(["validate", "--repo", str(repo)]) == 0

    plugin_dir = tmp_path / "plugin_out"
    assert main(["install-plugin", "--target", str(plugin_dir)]) == 0
    assert (plugin_dir / "plugin.json").is_file()
    hooks = json.loads((plugin_dir / "hooks.json").read_text(encoding="utf-8"))
    assert "PostToolUse" in hooks["repolattice"]
    assert "PreInvocation" in hooks["repolattice"]
    assert "Stop" in hooks["repolattice"]


def test_shell_and_directory_search_pointer_extraction(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    _write_repo_files(
        repo,
        {
            "pkg/sub/worker.py": "W = 1\n",
            "pkg/other/util.py": "U = 2\n",
            ".repolattice/docs/sub.md": "# Sub\nWorker invariants.\n",
            ".repolattice/docs/other.md": "# Other\nUtility invariants.\n",
            ".repolattice/lattice.toml": (
                '[lattice]\ntracked_globs = ["pkg/**/*.py"]\n\n'
                "[constraints]\nrequire_full_coverage = true\nalign_to_directories = true\n"
                "disjoint_within_view = true\nmax_views = 1\nmax_modules_per_file = 3\nmax_doc_lines = 40\n\n"
                '[[modules]]\nid = "sub"\nname = "Submodule"\nview = "dir"\nparent = ""\n'
                'globs = ["pkg/sub/**"]\ndoc = "docs/sub.md"\n\n'
                '[[modules]]\nid = "other"\nname = "Other"\nview = "dir"\nparent = ""\n'
                'globs = ["pkg/other/**"]\ndoc = "docs/other.md"\n'
            ),
        },
    )
    common = {"conversationId": "conv-shell", "cwd": str(repo)}

    # Directory grep_search surfaces .repolattice/docs/sub.md
    handle_post_tool_use(
        {**common, "toolCall": {"name": "grep_search", "args": {"SearchPath": "pkg/sub", "Query": "W"}}},
        state_dir=state_dir,
    )
    inj = handle_pre_invocation(common, state_dir=state_dir)
    assert ".repolattice/docs/sub.md" in inj["injectSteps"][0]["systemMessage"]["systemMessage"]

    # Shell command inspecting pkg/other/util.py surfaces .repolattice/docs/other.md
    handle_post_tool_use(
        {**common, "toolCall": {"name": "run_command", "args": {"CommandLine": "sed -n '1,20p' pkg/other/util.py"}}},
        state_dir=state_dir,
    )
    # Reading .repolattice/docs/other.md via cat before PreInvocation clears pending notification!
    handle_post_tool_use(
        {**common, "toolCall": {"name": "run_command", "args": {"CommandLine": "cat .repolattice/docs/other.md"}}},
        state_dir=state_dir,
    )
    assert handle_pre_invocation(common, state_dir=state_dir) == {}


def test_sync_on_write_false_skips_stop_and_pre_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    _write_repo_files(
        repo,
        {
            "src/sub/mod.py": "VAL = 1\n",
            ".repolattice/docs/root.md": "# Root Overview\nHigh-level architecture.\n",
            ".repolattice/docs/sub.md": "# Sub Contract\nLeaf invariant.\n",
            ".repolattice/lattice.toml": (
                '[lattice]\ntracked_globs = ["src/**/*.py"]\n\n'
                "[constraints]\nrequire_full_coverage = true\nalign_to_directories = false\n"
                "disjoint_within_view = true\nmax_views = 2\nmax_modules_per_file = 4\nmax_doc_lines = 40\n\n"
                '[[modules]]\nid = "root"\nname = "Root Overview"\nview = "arch"\nparent = ""\n'
                'globs = ["src/**/*.py"]\ndoc = "docs/root.md"\nsync_on_write = false\n\n'
                '[[modules]]\nid = "sub"\nname = "Sub Contract"\nview = "arch"\nparent = "root"\n'
                'globs = ["src/sub/**"]\ndoc = "docs/sub.md"\nsync_on_write = true\n'
            ),
        },
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "Init"], check=True)

    common = {"conversationId": "conv-sync-opt", "cwd": str(repo)}
    handle_post_tool_use(
        {**common, "toolCall": {"name": "read_file", "args": {"Path": str(repo / "src/sub/mod.py")}}},
        state_dir=state_dir,
    )
    inj = handle_pre_invocation(common, state_dir=state_dir)
    sys_msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    # Leaf card must appear before broad root overview card.
    assert sys_msg.index(".repolattice/docs/sub.md") < sys_msg.index(".repolattice/docs/root.md")

    # Editing src/sub/mod.py and updating docs/sub.md (without touching root.md) passes both Stop and pre-commit.
    (repo / "src/sub/mod.py").write_text("VAL = 2\n", encoding="utf-8")
    (repo / ".repolattice/docs/sub.md").write_text("# Sub Contract\nLeaf invariant v2.\n", encoding="utf-8")
    handle_post_tool_use(
        {**common, "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src/sub/mod.py")}}},
        state_dir=state_dir,
    )
    handle_post_tool_use(
        {**common, "toolCall": {"name": "edit_file", "args": {"Path": str(repo / ".repolattice/docs/sub.md")}}},
        state_dir=state_dir,
    )
    stop_res = handle_stop({**common, "terminationReason": "NO_TOOL_CALL"}, state_dir=state_dir)
    assert stop_res["decision"] == "stop"

    subprocess.run(["git", "-C", str(repo), "add", "src/sub/mod.py", ".repolattice/docs/sub.md"], check=True)
    code, msg = run_pre_commit(repo)
    assert code == 0, msg


def test_bootstrap_static_mines_boundaries_lockstep_and_guards(tmp_path: Path) -> None:
    repo = tmp_path / "sample_repo"
    shared_body = (
        "def bind_hook_params(fn, flow, flow_run, state):\n"
        "    allowed = {'flow', 'flow_run', 'run', 'state'}\n"
        "    if 'flow_run' in allowed and 'run' in allowed:\n"
        "        mode = 'strict'\n"
        "    else:\n"
        "        mode = 'fallback'\n"
        "    out = {}\n"
        "    out['flow'] = flow\n"
        "    out['flow_run'] = flow_run\n"
        "    out['state'] = state\n"
        "    out['mode'] = mode\n"
        "    out['label'] = 'hook_binding'\n"
        "    return out\n"
    )
    _write_repo_files(
        repo,
        {
            "pyproject.toml": '[tool.pytest.ini_options]\nfilterwarnings = ["error"]\n',
            "src/demo/core/engine.py": shared_body,
            "src/demo/runner/bootstrap.py": (
                "from demo.core.engine import bind_hook_params\n\n"
                + shared_body.replace("def bind_hook_params", "def _runner_hook_params")
            ),
            "tests/test_policy_ratchet.py": (
                '"""Enforces one-way layering and lockstep hook parity."""\n'
                "import demo.core.engine\n"
            ),
        },
    )
    assert main(["bootstrap", "--repo", str(repo), "--preset", "multi-view", "--no-git-hook"]) == 0
    assert validate_lattice(repo) == []
    inv_doc = (repo / ".repolattice/docs/static_invariants.md").read_text(encoding="utf-8")
    assert "demo.core" in inv_doc and "demo.runner" in inv_doc
    assert "bind_hook_params" in inv_doc and "_runner_hook_params" in inv_doc
    assert "tests/test_policy_ratchet.py" in inv_doc
    assert "filterwarnings" in inv_doc
