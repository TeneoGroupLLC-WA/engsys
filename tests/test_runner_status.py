"""Tests for the read-only runner status check that guards listener upgrades."""

import base64
import io
import json
import urllib.error
from pathlib import Path

import pytest
from test_upgrade_runner import VALUES

from engsys.host_config import host_settings
from install import runner_status
from install.install_common import InstallError

APP = runner_status.StatusApp("12345", Path("/etc/x/key.pem"))
TOKEN = "ghs_" + "a" * 36


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def api(answers):
    """A fake GitHub API: each request takes the next answer, or raises it."""
    seen = []
    # A copy, so a test that runs twice in one process has its answers again.
    answers = list(answers)

    def opener(request, timeout):
        assert timeout == runner_status.API_TIMEOUT_SEC
        body = json.loads(request.data) if request.data else None
        seen.append((request.get_method(), request.full_url, request.headers, body))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Response(json.dumps(answer).encode())

    return opener, seen


def check(spec=None, answers=None, **kwargs):
    spec = spec or host_settings(VALUES)
    opener, seen = api(answers)
    found = runner_status.busy(
        APP, spec, opener=opener, sign=lambda key, data: b"sig", clock=lambda: 1000.0, **kwargs
    )
    return found, seen


@pytest.fixture(autouse=True)
def private_key(monkeypatch):
    checked = []
    monkeypatch.setattr(runner_status, "check_private", checked.append)
    return checked


def runners(*items):
    return {"runners": list(items)}


def test_status_app_reads_its_settings():
    values = {
        "ENGSYS_RUNNER_STATUS_APP_ID": "12345",
        "ENGSYS_RUNNER_STATUS_APP_KEY_FILE": "/etc/x/key.pem",
    }
    assert runner_status.status_app(values) == APP
    with pytest.raises(InstallError, match="ENGSYS_RUNNER_STATUS_APP_ID"):
        runner_status.status_app({**values, "ENGSYS_RUNNER_STATUS_APP_ID": "0"})
    for key in ("/tmp/key.pem", "/etc/../root/key", "relative", ""):
        with pytest.raises(InstallError, match="ENGSYS_RUNNER_STATUS_APP_KEY_FILE"):
            runner_status.status_app({**values, "ENGSYS_RUNNER_STATUS_APP_KEY_FILE": key})


@pytest.mark.parametrize("flag", [True, False])
def test_busy_reads_the_repository_runner_with_administration_read(private_key, flag):
    spec = host_settings(VALUES)
    answers = [{"id": 7}, {"token": TOKEN}, runners({"name": spec.name, "busy": flag})]
    found, seen = check(spec, answers)
    assert found is flag
    assert private_key == [APP.key_file]
    (m1, u1, h1, b1), (m2, u2, h2, b2), (m3, u3, h3, b3) = seen
    assert (m1, u1) == ("GET", f"https://api.github.com/repos/{spec.repository}/installation")
    assert h1["Authorization"].startswith("Bearer ") and h1["Authorization"].count(".") == 2
    claims = h1["Authorization"].split(".")[1]
    decoded = json.loads(base64.urlsafe_b64decode(claims + "=="))
    assert decoded == {"iat": 940, "exp": 1540, "iss": "12345"}
    assert (m2, u2) == ("POST", "https://api.github.com/app/installations/7/access_tokens")
    assert b2 == {"permissions": {"administration": "read"}}
    assert (m3, u3) == (
        "GET",
        f"https://api.github.com/repos/{spec.repository}/actions/runners?name={spec.name}",
    )
    assert h3["Authorization"] == f"Bearer {TOKEN}" and b3 is None
    assert h3["User-agent"] == "engsys-runner-upgrade"


def test_busy_reads_an_organization_runner_with_self_hosted_runners_read():
    spec = host_settings({**VALUES, "ENGSYS_GITHUB_RUNNER_GROUP": "pool"})
    answers = [{"id": 9}, {"token": TOKEN}, runners({"name": spec.name, "busy": True})]
    found, seen = check(spec, answers)
    assert found is True
    assert seen[0][1] == f"https://api.github.com/orgs/{spec.owner}/installation"
    assert seen[1][3] == {"permissions": {"organization_self_hosted_runners": "read"}}
    assert seen[2][1].startswith(f"https://api.github.com/orgs/{spec.owner}/actions/runners?")


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ([{"id": True}], "no usable installation"),
        ([{"id": 0}], "no usable installation"),
        ([{"id": 7}, {"token": "short"}], "no usable token"),
        ([{"id": 7}, {"token": TOKEN}, {"runners": 3}], "no runner list"),
        ([{"id": 7}, {"token": TOKEN}, runners()], "lists 0 runners"),
        ([{"id": 7}, {"token": TOKEN}, runners({"name": "other", "busy": False})], "lists 0"),
        ([{"id": 7}, {"token": TOKEN}, runners({"name": "example", "busy": "no"})], "no busy"),
        ([[]], "unexpected answer"),
        ([urllib.error.HTTPError("u", 404, "no", None, None)], "returned 404"),
        ([OSError("down")], "could not be reached"),
    ],
)
def test_busy_fails_closed(answers, message):
    spec = host_settings(VALUES)
    for answer in answers:
        if isinstance(answer, dict) and isinstance(answer.get("runners"), list):
            for runner in answer["runners"]:
                runner["name"] = runner["name"].replace("example", spec.name)
    with pytest.raises(InstallError, match=message):
        check(spec, answers)


def test_busy_refuses_two_runners_with_the_name():
    spec = host_settings(VALUES)
    twice = runners({"name": spec.name, "busy": False}, {"name": spec.name, "busy": False})
    with pytest.raises(InstallError, match="lists 2 runners"):
        check(spec, [{"id": 7}, {"token": TOKEN}, twice])


def test_busy_needs_a_private_key_that_signs(monkeypatch):
    def unreadable(key):
        raise OSError("denied")

    monkeypatch.setattr(runner_status, "check_private", unreadable)
    with pytest.raises(InstallError, match="must be root's"):
        check(answers=[])

    def refuse(key, data):
        raise runner_status.DeployError("no")

    monkeypatch.setattr(runner_status, "check_private", lambda key: None)
    opener, seen = api([])
    with pytest.raises(InstallError, match="able to sign"):
        runner_status.busy(APP, host_settings(VALUES), opener=opener, sign=refuse)
    assert seen == []
