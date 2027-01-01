"""The settings file that names what a repository scores."""

import re
import subprocess
from pathlib import Path
from tempfile import mkdtemp

import pytest

from engsys import cli, mutation
from engsys.evidence import EvidenceError, write_json
from engsys.scope import (
    SETTINGS_FILE,
    Settings,
    changed_sources,
    checkout_settings,
    read_settings,
)
from engsys.workspace import git

CHECKOUT = Path(__file__).resolve().parents[1]
BODY = "def alpha(x):\n    return x + 5\n\n\ndef beta(x):\n    return x - 2\n"
EDITED = BODY.replace("+ 5", "+ 9")
VALID = {
    "source_folders": '["lib"]',
    "test_folders": '["checks"]',
    "also_copy": '["pyproject.toml"]',
}


@pytest.fixture(autouse=True)
def local_run(monkeypatch):
    for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "ENGSYS_CHECK_MATRIX"):
        monkeypatch.delenv(name, raising=False)


def settings_text(**changes):
    lines = [f"{key} = {value}" for key, value in (VALID | changes).items() if value is not None]
    return "\n".join(["[mutation]", *lines, ""])


def write(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def configure(root, **changes):
    """Write the settings file, and the engine's own settings to match it."""
    chosen = VALID | changes
    text = (CHECKOUT / "pyproject.toml").read_text(encoding="utf-8")
    for key, name in (
        ("source_folders", "source_paths"),
        ("test_folders", "pytest_add_cli_args_test_selection"),
        ("also_copy", "also_copy"),
    ):
        text, count = re.subn(rf"^{name} = .*$", f"{name} = {chosen[key]}", text, flags=re.M)
        assert count == 1
    write(root, {SETTINGS_FILE: settings_text(**changes), "pyproject.toml": text})


def commit(root):
    git(root, "add", "-A")
    options = ("user.name=CI Fixture", "user.email=ci@example.invalid", "core.hooksPath=/dev/null")
    settings = [part for option in options for part in ("-c", option)]
    git(root, *settings, "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def repository(tmp_path):
    """A repository with its own folders, a trusted checkout of its settings, and its base."""
    root, trusted = tmp_path / "repository", tmp_path / "trusted"
    root.mkdir()
    git(root, "init", "-q")
    configure(root)
    configure(trusted)
    write(trusted, {"ci/gates.toml": "[thresholds]\nmutation = 85\n"})
    write(root, {"lib/sample.py": BODY, "checks/test_sample.py": "", "other/tool.py": BODY})
    return root, trusted, commit(root)


@pytest.fixture
def plan_of(tmp_path):
    def build(repository, scope="functions"):
        root, trusted, base = repository
        workspace = Path(mkdtemp(prefix="plan-", dir=tmp_path))
        return mutation.make_plan(
            root, workspace, scope, None if scope == "full" else base, 1, trusted
        )

    return build


def planned(plan):
    return [name for shard in plan.shards for name in shard]


def test_engsys_s_own_file_names_its_folders():
    assert checkout_settings(CHECKOUT) == Settings(
        (Path("src/engsys"), Path("install"), Path("ci")),
        (Path("tests"),),
        (Path("pyproject.toml"), Path(".env.example")),
    )
    mutation.check_engine_settings(CHECKOUT, checkout_settings(CHECKOUT))


def test_the_settings_are_read_in_their_order():
    settings = read_settings(settings_text(source_folders='["src/b", "a"]').encode())
    assert settings.source_folders == (Path("src/b"), Path("a"))
    assert settings.test_folders == (Path("checks"),)
    assert settings.also_copy == (Path("pyproject.toml"),)


PLAIN = "source_folders must name paths inside the repository, not "
SHAPE = r"needs one \[mutation\] table with source_folders, test_folders, also_copy\."


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[mutation", "is not valid TOML"),
        ("", SHAPE),
        ("mutation = 1", SHAPE),
        (settings_text(also_copy=None), SHAPE),
        (settings_text(extra='["a"]'), SHAPE),
        (settings_text() + "[other]\n", SHAPE),
        (settings_text(source_folders="[]"), "source_folders must be a list with at least one"),
        (settings_text(test_folders='"checks"'), "test_folders must be a list with at least one"),
        (settings_text(source_folders="[1]"), PLAIN + "1"),
        (settings_text(source_folders='["/lib"]'), PLAIN + "'/lib'"),
        (settings_text(source_folders='["."]'), PLAIN + "'.'"),
        (settings_text(source_folders='[""]'), PLAIN + "''"),
        (settings_text(source_folders='["./lib"]'), PLAIN + "'./lib'"),
        (settings_text(source_folders='["lib/"]'), PLAIN + "'lib/'"),
        (settings_text(source_folders='["a/../lib"]'), PLAIN + "'a/../lib'"),
        (settings_text(also_copy='["a", "a"]'), "also_copy names a path twice"),
        (settings_text(source_folders='["a", "a/b"]'), "the folders a and a/b overlap"),
        (settings_text(source_folders='["a/b/c", "a"]'), "the folders a/b/c and a overlap"),
        (settings_text(source_folders='["checks"]'), "the folders checks and checks overlap"),
        (settings_text(test_folders='["lib/tests"]'), "the folders lib and lib/tests overlap"),
    ],
)
def test_an_invalid_settings_file_fails(text, message):
    with pytest.raises(EvidenceError, match=f"^{re.escape(SETTINGS_FILE)}:? {message}"):
        read_settings(text.encode())


def test_a_file_that_is_not_text_or_is_missing_fails(tmp_path):
    with pytest.raises(EvidenceError, match="is not valid TOML"):
        read_settings(b"\xff")
    with pytest.raises(EvidenceError, match="is missing or unreadable"):
        checkout_settings(tmp_path)


def test_a_repository_is_scored_in_its_own_folders(repository, plan_of):
    root, trusted, base = repository
    write(root, {"lib/sample.py": EDITED, "other/tool.py": EDITED})
    head = commit(root)
    # An edit on disk that isn't committed changes nothing.
    configure(root, source_folders='["other"]')
    plan = plan_of(repository)
    assert list(plan.catalog) == ["lib/sample.py"]
    assert planned(plan)
    assert all("alpha" in name for name in planned(plan))
    assert mutation.scored_folders(root, head, trusted) == (Path("lib"), Path("lib"))


def test_a_full_run_scores_only_the_named_folders(repository, plan_of):
    assert list(plan_of(repository, "full").catalog) == ["lib/sample.py"]


def test_an_added_folder_is_scored_at_once(repository, plan_of):
    root, _, _ = repository
    configure(root, source_folders='["lib", "other"]')
    write(root, {"other/tool.py": EDITED})
    commit(root)
    assert list(plan_of(repository).catalog) == ["other/tool.py"]


@pytest.mark.parametrize("scope", ["functions", "full"])
def test_a_change_cannot_take_its_own_files_out_of_scope(repository, plan_of, scope):
    root, _, _ = repository
    configure(root, source_folders='["other"]')
    write(root, {"lib/sample.py": EDITED})
    commit(root)
    with pytest.raises(EvidenceError, match=r"drops the source folder of lib/sample\.py"):
        plan_of(repository, scope)


@pytest.mark.parametrize("scope", ["functions", "full"])
def test_a_source_folder_can_be_renamed(repository, plan_of, scope):
    root, _, _ = repository
    configure(root, source_folders='["app"]')
    (root / "lib").rename(root / "app")
    commit(root)
    plan = plan_of(repository, scope)
    assert list(plan.catalog) == ["app/sample.py"]
    assert {"alpha", "beta"} == {
        word for word in ("alpha", "beta") if any(word in n for n in planned(plan))
    }


@pytest.mark.parametrize("key", ["source_folders", "test_folders"])
def test_a_named_folder_must_exist(repository, plan_of, key):
    root, _, _ = repository
    configure(root, **{key: '["pyproject.toml"]', "also_copy": '["notes"]'})
    commit(root)
    with pytest.raises(EvidenceError, match=r"the folder pyproject\.toml does not exist"):
        plan_of(repository)


def test_both_copies_of_the_file_are_required(repository, plan_of):
    root, trusted, _ = repository
    (trusted / SETTINGS_FILE).unlink()
    with pytest.raises(EvidenceError, match="is missing"):
        plan_of(repository)
    configure(trusted)
    (root / SETTINGS_FILE).unlink()
    commit(root)
    with pytest.raises(EvidenceError, match="is missing"):
        plan_of(repository)


@pytest.mark.parametrize("key", list(VALID))
def test_the_engine_must_use_the_same_settings(repository, plan_of, key):
    root, _, _ = repository
    (root / "more").mkdir()
    write(root, {"more/notes.txt": "", SETTINGS_FILE: settings_text(**{key: '["more"]'})})
    commit(root)
    with pytest.raises(EvidenceError, match="differs from the repository's settings"):
        plan_of(repository)


INTERNAL = "MUTANT_" + "UNDER_TEST"


@pytest.mark.parametrize(
    "name", ["checks/deep/helper.txt", "data.txt", "extra/deep/data.txt", "other/conftest.py"]
)
def test_engine_internals_are_rejected_in_all_that_the_engine_copies(repository, plan_of, name):
    root, _, _ = repository
    configure(root, also_copy='["pyproject.toml", "data.txt", "extra"]')
    write(root, {"data.txt": "", "extra/data.txt": "", "unused.txt": INTERNAL})
    commit(root)
    plan_of(repository)
    write(root, {name: INTERNAL})
    commit(root)
    with pytest.raises(EvidenceError, match=f"engine internals: {re.escape(name)}"):
        plan_of(repository)


def test_a_test_folder_that_only_the_trusted_copy_names_is_still_searched(repository, plan_of):
    root, _, _ = repository
    configure(root, test_folders='["trials"]')
    write(root, {"trials/test_sample.py": "", "checks/test_sample.py": INTERNAL})
    commit(root)
    with pytest.raises(EvidenceError, match=r"engine internals: checks/test_sample\.py"):
        plan_of(repository)


def test_a_folder_name_is_not_a_pattern(repository):
    root, _, base = repository
    write(root, {"li?/sample.py": BODY, "lib/sample.py": EDITED})
    head = commit(root)
    found = changed_sources(root, base, head, "functions", (Path("li?"),))
    assert found == {Path("li?/sample.py"): "the file is new"}


def test_an_exemption_in_an_added_folder_uses_up_the_allowance(
    repository, plan_of, tmp_path, monkeypatch, capsys
):
    root, trusted, base = repository
    configure(root, source_folders='["lib", "other"]')
    exempted = BODY.replace(
        "    return x + 5", "    x = x * 3  # pragma: no mutate - fixture\n    return x + 9"
    )
    write(root, {"other/tool.py": exempted})
    commit(root)
    plan = plan_of(repository)
    names = sorted(planned(plan))
    outcomes = dict.fromkeys(names, "killed") | {names[0]: "survived"}
    assert 100 * (len(names) - 1) < 85 * len(names)
    report = tmp_path / "report.json"
    write_json(report, mutation.merge(plan, [mutation.Fragment(plan.digest(), 0, outcomes)]))
    monkeypatch.chdir(root)
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(report)]
    assert cli.main([*args, "--trusted", str(trusted)]) == 1
    output = capsys.readouterr().out
    assert "Mutation: exempted: other/tool.py" in output
    assert "reason: fixture" in output


def test_every_command_reads_the_trusted_checkout(
    repository, plan_of, tmp_path, monkeypatch, capsys
):
    root, trusted, base = repository
    write(root, {"lib/sample.py": EDITED})
    commit(root)
    plan = plan_of(repository)
    fragment = mutation.Fragment(plan.digest(), 0, dict.fromkeys(planned(plan), "killed"))
    report, plan_file, fragments = (tmp_path / name for name in ("r.json", "p.json", "f"))
    monkeypatch.chdir(root)
    monkeypatch.setattr(mutation, "run_shard", lambda *_: fragment)
    scoped = ["--scope", "functions", "--base", base, "--trusted", str(trusted)]
    sizes = ["--min-mutants", "100", "--shards-per-job", "1", "--max-jobs", "1"]
    commands = [
        ["mutation-plan", "--plan", str(plan_file), *sizes, *scoped],
        ["mutation-merge", "--plan", str(plan_file), "--fragments", str(fragments)]
        + ["--report", str(report), *scoped],
        ["mutation", "--report", str(report), *scoped],
        ["mutation-score", "--report", str(report), *scoped],
    ]
    fragments.mkdir()
    write_json(fragments / "0.json", {"fragments": [mutation.fragment_data(fragment)]})
    for command in commands:
        assert cli.main(command) == 0, capsys.readouterr().err
    assert f"mutants={len(planned(plan))}\n" in capsys.readouterr().out
    # "mutation-merge" and "mutation" remove their report first, so the score needs it back.
    saved = report.read_text(encoding="utf-8")
    (trusted / SETTINGS_FILE).unlink()
    for command in commands:
        report.write_text(saved, encoding="utf-8")
        assert cli.main(command) == 2
        assert "ci/engsys.toml is missing or unreadable" in capsys.readouterr().err


def test_a_symbolic_link_cannot_stand_for_a_folder(repository, plan_of):
    root, _, _ = repository
    configure(root, source_folders='["lib", "linked"]')
    (root / "linked").symlink_to("other", target_is_directory=True)
    commit(root)
    with pytest.raises(EvidenceError, match="require regular files"):
        plan_of(repository)


def test_the_settings_of_a_commit_without_the_file_are_an_error(repository):
    root, trusted, _ = repository
    (root / SETTINGS_FILE).unlink()
    with pytest.raises(subprocess.CalledProcessError):
        mutation.scored_folders(root, commit(root), trusted)


def test_changed_python_files_in_no_listed_folder_are_named(repository):
    root, trusted, _ = repository
    write(root, {"other/gone.py": BODY, "other/moved.py": BODY.replace("x", "y")})
    base = commit(root)
    configure(root, test_folders='["trials"]')
    configure(trusted, source_folders='["lib", "kept"]')
    (root / "lib" / "sample.py").write_text(EDITED, encoding="utf-8")
    (root / "other" / "gone.py").unlink()
    (root / "other" / "moved.py").rename(root / "other" / "new|name.py")
    listed = ["kept/a.py", "checks/test_a.py", "trials/test_b.py"]
    write(root, dict.fromkeys([*listed, "other/conftest.py", "other/notes.txt", "top.py"], BODY))
    write(root, {"other/tool.py": EDITED})
    head = commit(root)
    assert mutation.unlisted_files(root, base, head, trusted) == [
        "other/new|name.py",
        "other/tool.py",
        "top.py",
    ]


def test_the_score_names_a_changed_file_that_nothing_scores(
    repository, plan_of, tmp_path, monkeypatch, capsys
):
    root, trusted, base = repository
    write(root, {"lib/sample.py": EDITED, "other/tool.py": EDITED})
    commit(root)
    plan = plan_of(repository)
    fragment = mutation.Fragment(plan.digest(), 0, dict.fromkeys(planned(plan), "killed"))
    report = tmp_path / "report.json"
    write_json(report, mutation.merge(plan, [fragment]))
    monkeypatch.chdir(root)
    args = ["mutation-score", "--scope", "functions", "--base", base, "--report", str(report)]
    assert cli.main([*args, "--trusted", str(trusted)]) == 0
    line = "Mutation: not scored, in no listed folder: ` other/tool.py `\n"
    assert line in capsys.readouterr().out


def test_a_mutation_job_runs_with_its_own_commit_s_settings(repository, plan_of, monkeypatch):
    root, _, _ = repository
    write(root, {"lib/sample.py": EDITED})
    commit(root)
    plan = plan_of(repository)
    seen = []

    def run_shard(workspace, actual, index, invoke):
        seen.append(checkout_settings(workspace).source_folders)
        return mutation.Fragment(actual.digest(), index, {})

    monkeypatch.setattr(mutation, "run_shard", run_shard)
    mutation.run_job(root, plan, 0, 1, lambda *_: 0)
    assert seen == [(Path("lib"),)]
    write(root, {"checks/test_sample.py": INTERNAL})
    plan = mutation.replace(plan, revision=commit(root))
    with pytest.raises(EvidenceError, match=r"engine internals: checks/test_sample\.py"):
        mutation.run_job(root, plan, 0, 1, lambda *_: 0)
