"""Check what a release run trusts and is named, and that a foreign branch is refused.

These read the workflows' own expressions and guard scripts and run them, so that a text
that is only in a comment, or a changed operator, can't pass.
"""

import ast
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace as Values

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def evaluate(expression, github):
    """The value of a workflow expression for one event.

    GitHub's ``||`` and ``&&`` give one of their operands and bind as Python's ``or`` and
    ``and`` do. Only string literals, ``==``, ``!=``, ``format`` and the ``github`` context
    are read, and anything else fails. ``==`` is exact here and ignores case on GitHub,
    which no case below depends on.
    """
    body = re.fullmatch(r"\$\{\{(.*)\}\}", expression.strip(), re.DOTALL).group(1)
    # Odd parts are string literals, which stay as they are.
    parts = re.split(r"('[^']*')", body)
    parts[::2] = [part.replace("||", " or ").replace("&&", " and ") for part in parts[::2]]
    code = " ".join("".join(parts).split())
    return value(ast.parse(code, mode="eval").body, github)


def value(node, github):
    match node:
        case ast.Constant(value=str(text)):
            return text
        case ast.Name(id="github"):
            return github
        case ast.Attribute(value=owner, attr=attribute):
            return getattr(value(owner, github), attribute)
        case ast.BoolOp(op=operator, values=operands):
            for operand in operands:
                result = value(operand, github)
                if bool(result) == isinstance(operator, ast.Or):
                    break
            return result
        case ast.Compare(left=left, ops=[ast.Eq() | ast.NotEq() as operator], comparators=[right]):
            equal = value(left, github) == value(right, github)
            return equal == isinstance(operator, ast.Eq)
        case ast.Call(func=ast.Name(id="format"), args=[template, *values], keywords=[]):
            return value(template, github).format(*(value(item, github) for item in values))
    raise AssertionError(f"unread expression: {ast.dump(node)}")


def event(name, base_ref="", ref="refs/heads/main", sha="pushed"):
    pull_request = Values(number=7, base=Values(sha="base" if base_ref else ""))
    return Values(
        event_name=name,
        base_ref=base_ref,
        ref=ref,
        sha=sha,
        event=Values(pull_request=pull_request, repository=Values(default_branch="main")),
    )


RELEASE = event("pull_request", base_ref="prod", ref="refs/pull/7/merge")
INTO_MAIN = event("pull_request", base_ref="main", ref="refs/pull/7/merge")


@pytest.mark.parametrize(
    ("github", "trusted"),
    [
        # A release trusts main's tip: prod holds the last release's older code.
        (RELEASE, "main"),
        (INTO_MAIN, "base"),
        (event("push"), "pushed"),
        (event("workflow_dispatch"), "pushed"),
        (event("workflow_dispatch", ref="refs/heads/other"), "main"),
    ],
)
def test_ci_takes_the_trusted_code_from_the_right_commit(github, trusted):
    steps = workflow("ci.yml")["jobs"]["route"]["steps"]
    checkouts = [step for step in steps if step.get("with", {}).get("path") == "trusted"]
    assert len(checkouts) == 1
    assert evaluate(checkouts[0]["with"]["ref"], github) == trusted


@pytest.mark.parametrize("name", ["ci.yml", "data-checks.yml"])
@pytest.mark.parametrize(
    ("github", "title"),
    [
        (RELEASE, "Release test of #7 against prod base"),
        # A blank run name makes GitHub use its usual title.
        (INTO_MAIN, " "),
        (event("push"), " "),
    ],
)
def test_only_a_release_run_gets_the_release_name(name, github, title):
    assert evaluate(workflow(name)["run-name"], github) == title


@pytest.mark.parametrize(
    ("name", "pull_request_event"),
    [("ci.yml", "pull_request"), ("data-checks.yml", "pull_request_target")],
)
@pytest.mark.parametrize(
    ("trigger", "ref", "refused"),
    [
        (None, "refs/pull/7/merge", False),
        ("push", "refs/heads/main", False),
        ("workflow_dispatch", "refs/heads/main", False),
        ("workflow_dispatch", "refs/heads/other", True),
        # Branch names that differ only in case are different branches.
        ("workflow_dispatch", "refs/heads/Main", True),
    ],
)
def test_the_guard_refuses_a_run_from_another_branch(
    name, pull_request_event, trigger, ref, refused
):
    guard = workflow(name)["jobs"]["route"]["steps"][0]
    assert guard["name"] == "Refuse a run from another branch"
    # Nothing may skip the step or let the job go on after it fails.
    assert not {"if", "continue-on-error"} & set(guard)
    env = {
        "PATH": os.environ["PATH"],
        "EVENT": trigger or pull_request_event,
        "REF": ref,
        "DEFAULT": "main",
    }
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", guard["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == (1 if refused else 0), done.stderr
    assert done.stderr == ("Start this run from the default branch.\n" if refused else "")
