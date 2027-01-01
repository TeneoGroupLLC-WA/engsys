import base64
import hashlib
import io
import json
import os
import signal
import subprocess
import urllib.error
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import vm_controller as vm

DIGEST = "ab" * 32
ORG = "example-org"
VALUES = {
    "ENGSYS_VM_ORGANIZATION": "example-org",
    "ENGSYS_VM_REPOSITORIES": "example-org/app, tool,App",
    "ENGSYS_VM_LABEL": "engsys-vm",
    "ENGSYS_VM_RUNNER_GROUP": "engsys vm pool",
    "ENGSYS_VM_IMAGE": "/srv/example-ci/vm/base.qcow2",
    "ENGSYS_VM_IMAGE_SHA256": DIGEST,
    "ENGSYS_GITHUB_APP_ID": "12345",
    "ENGSYS_GITHUB_APP_KEY_FILE": "/etc/engsys/vm/app.pem",
    "ENGSYS_VM_HOST_ID": "host-a",
}
GIB = 1 << 30
MIB = 1 << 20
ENOUGH = 64 * GIB
ENOUGH_DISK = 1024 * GIB


@pytest.fixture
def settings():
    return vm.parse(VALUES)


def test_parse_reads_required_values_and_defaults(settings):
    assert settings == vm.Settings(
        organization="example-org",
        repositories=(("example-org", "app"), ("example-org", "tool")),
        label="engsys-vm",
        runner_group="engsys vm pool",
        image=Path("/srv/example-ci/vm/base.qcow2"),
        image_sha256=DIGEST,
        app_id="12345",
        app_key=Path("/etc/engsys/vm/app.pem"),
        maximum=2,
        memory_mib=8192,
        overhead_mib=1024,
        disk_gib=40,
        reserve_mib=6144,
        poll_sec=15,
        idle_sec=600,
        lifetime_sec=21600,
        free_bytes=8589934592,
        sample_sec=5,
        host_id="host-a",
    )
    assert settings.prefix == "engsys-vm-host-a_"
    assert not "engsys-vm-host-a-west_0-aa".startswith(settings.prefix)


def test_host_id_defaults_to_the_short_host_name(monkeypatch):
    values = {k: v for k, v in VALUES.items() if k != "ENGSYS_VM_HOST_ID"}
    monkeypatch.setattr(vm.socket, "gethostname", lambda: "CI_Box-07.example.test")
    assert vm.parse(values).host_id == "ci-box-07"
    monkeypatch.setattr(vm.socket, "gethostname", lambda: "-" + "a" * 30)
    assert vm.parse(values).host_id == "a" * 12
    monkeypatch.setattr(vm.socket, "gethostname", lambda: "___")
    with pytest.raises(vm.SettingsError, match="ENGSYS_VM_HOST_ID to 1-12"):
        vm.parse(values)
    for bad in ("Host", "a" * 13, "-a", "a-", "a_b"):
        with pytest.raises(vm.SettingsError, match="ENGSYS_VM_HOST_ID"):
            vm.parse(VALUES | {"ENGSYS_VM_HOST_ID": bad})


def test_check_host_requires_the_pool_to_fit_in_memory(settings):
    need = (2 * (8192 + 1024) + 6144) * MIB
    vm.check_host(settings, need, ENOUGH_DISK)
    with pytest.raises(vm.SettingsError) as refused:
        vm.check_host(settings, need - 1, ENOUGH_DISK)
    assert str(refused.value) == (
        "ENGSYS_VM_MAX x (ENGSYS_VM_MEMORY_MIB + ENGSYS_VM_MEMORY_OVERHEAD_MIB) + "
        "ENGSYS_VM_HOST_RESERVE_MIB exceeds memory."
    )


def test_check_host_requires_every_largest_overlay_and_the_reserve_to_fit_on_disk(settings):
    # Two 40 GiB overlays and the 8 GiB reserve.
    need = 2 * 40 * GIB + 8 * GIB
    vm.check_host(settings, ENOUGH, need)
    message = (
        "ENGSYS_VM_MAX x ENGSYS_VM_DISK_GIB + ENGSYS_FREE_BYTES exceeds the size of the "
        "VM overlays' filesystem."
    )
    with pytest.raises(vm.SettingsError) as refused:
        vm.check_host(settings, ENOUGH, need - 1)
    assert str(refused.value) == message
    # Memory is checked first, and either check alone refuses.
    with pytest.raises(vm.SettingsError, match="exceeds memory"):
        vm.check_host(settings, 0, need - 1)
    smaller = vm.parse(VALUES | {"ENGSYS_VM_MAX": "4", "ENGSYS_VM_DISK_GIB": "20"})
    vm.check_host(smaller, ENOUGH, need)


def test_overlay_folder_is_the_slots_folder_once_it_exists(tmp_path):
    image = tmp_path / "base.qcow2"
    assert vm.overlay_folder(image) == tmp_path
    (tmp_path / "slots").write_text("")
    assert vm.overlay_folder(image) == tmp_path
    (tmp_path / "slots").unlink()
    (tmp_path / "slots").mkdir()
    assert vm.overlay_folder(image) == tmp_path / "slots"


def test_admission_measures_the_slots_folder(make, settings, monkeypatch):
    seen = []
    controller, _, _, _ = make(free_disk=lambda path: seen.append(path) or 1000 * GIB)
    monkeypatch.setattr(vm, "overlay_folder", lambda image: Path("/srv/example-ci/vm/slots"))
    assert controller.admit(START) is None
    assert seen == [Path("/srv/example-ci/vm/slots")]


def test_disk_size_reads_the_filesystem_total(tmp_path):
    assert vm.disk_size(tmp_path) == vm.shutil.disk_usage(tmp_path).total


def test_load_settings_measures_the_image_folder(tmp_path):
    path = tmp_path / "settings.env"
    write_settings(path, VALUES)
    seen = []
    vm.load_settings(path, lambda: ENOUGH, lambda folder: seen.append(folder) or ENOUGH_DISK)
    assert seen == [Path("/srv/example-ci/vm")]


def test_parse_accepts_launcher_keys_and_ignores_other_settings():
    extra = {key: "x" for key in vm.LAUNCHER_KEYS} | {"ENGSYS_RUNNER_SLOTS": "4"}
    assert vm.parse(VALUES | extra).maximum == 2


@pytest.mark.parametrize("key", vm.REQUIRED)
def test_parse_requires_each_value(key):
    with pytest.raises(vm.SettingsError, match=f"Set {key}."):
        vm.parse(VALUES | {key: ""})
    with pytest.raises(vm.SettingsError, match=f"Set {key}."):
        vm.parse({k: v for k, v in VALUES.items() if k != key})


@pytest.mark.parametrize(
    "change,message",
    [
        ({"ENGSYS_VM_SPEED": "1"}, "Unknown VM setting ENGSYS_VM_SPEED"),
        ({"ENGSYS_VM_ORGANIZATION": "-bad"}, "organization name"),
        ({"ENGSYS_VM_REPOSITORIES": "-bad/app"}, "-bad/app names an invalid organization"),
        ({"ENGSYS_VM_REPOSITORIES": "a/b/app"}, "a/b/app names an invalid organization"),
        ({"ENGSYS_VM_REPOSITORIES": "app,.."}, "repositories, comma-separated"),
        ({"ENGSYS_VM_REPOSITORIES": "app,"}, "repositories, comma-separated"),
        ({"ENGSYS_VM_REPOSITORIES": "a b"}, "repositories, comma-separated"),
        ({"ENGSYS_VM_LABEL": "vm"}, "ENGSYS_VM_LABEL has an invalid value"),
        ({"ENGSYS_VM_RUNNER_GROUP": " pool"}, "ENGSYS_VM_RUNNER_GROUP has"),
        ({"ENGSYS_VM_IMAGE_SHA256": "AB" * 32}, "ENGSYS_VM_IMAGE_SHA256 has"),
        ({"ENGSYS_GITHUB_APP_ID": "0"}, "ENGSYS_GITHUB_APP_ID has"),
        ({"ENGSYS_VM_IMAGE": "vm/base.qcow2"}, "Set ENGSYS_VM_IMAGE to an absolute path"),
        ({"ENGSYS_GITHUB_APP_KEY_FILE": "/etc/../app.pem"}, "KEY_FILE to an absolute"),
        ({"ENGSYS_VM_IDLE_MIN": "30", "ENGSYS_VM_MAX_LIFETIME_MIN": "30"}, "above"),
    ],
)
def test_parse_rejects_invalid_values(change, message):
    with pytest.raises(vm.SettingsError, match=message):
        vm.parse(VALUES | change)


@pytest.mark.parametrize(
    "key,low,high,field,scale",
    [
        ("ENGSYS_VM_MAX", 1, 16, "maximum", 1),
        ("ENGSYS_VM_MEMORY_MIB", 1024, 262144, "memory_mib", 1),
        ("ENGSYS_VM_DISK_GIB", 16, 2048, "disk_gib", 1),
        ("ENGSYS_VM_HOST_RESERVE_MIB", 0, 262144, "reserve_mib", 1),
        ("ENGSYS_VM_POLL_SEC", 5, 300, "poll_sec", 1),
        ("ENGSYS_VM_IDLE_MIN", 1, 120, "idle_sec", 60),
        ("ENGSYS_FREE_BYTES", 1, 10**12, "free_bytes", 1),
        ("ENGSYS_PRESSURE_SAMPLE_SEC", 1, 60, "sample_sec", 1),
    ],
)
def test_parse_bounds_each_number(key, low, high, field, scale):
    base = VALUES | {"ENGSYS_VM_MAX_LIFETIME_MIN": "1440"}
    for value in (low, high):
        assert getattr(vm.parse(base | {key: str(value)}), field) == value * scale
    for value in (str(low - 1), str(high + 1), "01", "1.5", ""):
        with pytest.raises(vm.SettingsError, match=f"Set {key} to a whole number from {low}"):
            vm.parse(base | {key: value})


def test_parse_bounds_the_lifetime():
    assert vm.parse(VALUES | {"ENGSYS_VM_MAX_LIFETIME_MIN": "1440"}).lifetime_sec == 86400
    assert vm.parse(VALUES | {"ENGSYS_VM_IDLE_MIN": "1", "ENGSYS_VM_MAX_LIFETIME_MIN": "2"})
    for value in ("1", "1441"):
        with pytest.raises(vm.SettingsError, match="LIFETIME_MIN to a whole number from 2 to"):
            vm.parse(VALUES | {"ENGSYS_VM_MAX_LIFETIME_MIN": value})


def test_read_env_reads_assignments_and_skips_comments(tmp_path):
    path = tmp_path / "settings.env"
    path.write_text("# note\n\n ENGSYS_VM_MAX=3 \nENGSYS_VM_LABEL=a=b\n")
    assert vm.read_env(path) == {"ENGSYS_VM_MAX": "3", "ENGSYS_VM_LABEL": "a=b"}


@pytest.mark.parametrize("text", ["ENGSYS_VM_MAX\n", "OTHER=1\n", "ENGSYS_A=1\nENGSYS_A=2\n"])
def test_read_env_rejects_invalid_lines(tmp_path, text):
    path = tmp_path / "settings.env"
    path.write_text(text)
    with pytest.raises(vm.SettingsError, match="invalid line"):
        vm.read_env(path)


def test_sign_rs256_uses_openssl_with_the_key(monkeypatch):
    calls = []

    def fake(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, b"signature", b"")

    monkeypatch.setattr(vm.subprocess, "run", fake)
    assert vm.sign_rs256(Path("/k.pem"), b"data") == b"signature"
    assert calls == [
        (
            ["/usr/bin/openssl", "dgst", "-sha256", "-sign", "/k.pem"],
            {"input": b"data", "capture_output": True, "timeout": 20, "check": False},
        )
    ]


@pytest.mark.parametrize("code,output", [(1, b"signature"), (0, b"")])
def test_sign_rs256_reports_failure(monkeypatch, code, output):
    monkeypatch.setattr(
        vm.subprocess, "run", lambda args, **k: subprocess.CompletedProcess(args, code, output)
    )
    with pytest.raises(vm.ApiError, match="could not sign"):
        vm.sign_rs256(Path("/k.pem"), b"data")


def test_parse_time_reads_github_timestamps():
    assert vm.parse_time("2026-12-22T00:00:10Z") == 1797897610.0


def decode(part):
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Opener:
    def __init__(self, replies):
        self.replies = replies
        self.requests = []

    def __call__(self, request, timeout):
        assert timeout == 20
        self.requests.append(request)
        reply = self.replies[(request.get_method(), request.full_url)]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, list):
            reply = reply.pop(0)
        return Response(reply if isinstance(reply, bytes) else json.dumps(reply).encode())


def http_error(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "error", {}, None)


TOKEN = {"token": "installation-token", "expires_at": "2026-12-22T01:00:00Z"}
START = vm.parse_time("2026-12-22T00:00:00Z")


def client(settings, replies, now=START):
    opener = Opener(
        {
            ("GET", "https://api.github.com/orgs/example-org/installation"): {"id": 77},
            ("POST", "https://api.github.com/app/installations/77/access_tokens"): TOKEN,
        }
        | replies
    )
    signed = []

    def sign(key, data):
        signed.append((key, data))
        return b"sig"

    clock = [now]
    github = vm.GitHub(settings, ORG, opener=opener, sign=sign, clock=lambda: clock[0])
    return github, opener, signed, clock


def test_jwt_is_signed_by_the_app_key(settings):
    github, _, signed, _ = client(settings, {})
    header, body, signature = github.jwt().split(".")
    assert decode(header) == {"alg": "RS256", "typ": "JWT"}
    assert decode(body) == {"iat": int(START) - 60, "exp": int(START) + 540, "iss": "12345"}
    assert signature == base64.urlsafe_b64encode(b"sig").rstrip(b"=").decode()
    assert signed == [(settings.app_key, f"{header}.{body}".encode())]


def test_a_refused_token_names_the_repositories_the_app_must_reach(settings):
    url = "https://api.github.com/app/installations/77/access_tokens"
    github, _, _, _ = client(settings, {("POST", url): http_error(422)})
    with pytest.raises(vm.ApiError) as raised:
        github.authorize()
    names = ", ".join(settings.repositories_of(ORG))
    assert str(raised.value) == (
        f"GitHub returned 422 for POST /app/installations/77/access_tokens. The App's "
        f"installation on {ORG} must have access to every repository listed for it in "
        f"ENGSYS_VM_REPOSITORIES: {names}."
    )
    assert raised.value.status == 422


def test_other_token_errors_pass_through_unchanged(settings):
    url = "https://api.github.com/app/installations/77/access_tokens"
    github, _, _, _ = client(settings, {("POST", url): http_error(403)})
    with pytest.raises(vm.ApiError) as raised:
        github.authorize()
    assert str(raised.value) == "GitHub returned 403 for POST /app/installations/77/access_tokens."
    assert raised.value.status == 403


def test_requests_use_an_installation_token_until_it_nears_expiry(settings):
    url = "https://api.github.com/orgs/example-org/actions/runners/5"
    github, opener, signed, clock = client(settings, {("GET", url): {"busy": True}})
    assert github.busy(5) is True
    clock[0] = vm.parse_time(TOKEN["expires_at"]) - 301
    assert github.busy(5) is True
    assert len(signed) == 1
    clock[0] += 1
    assert github.busy(5) is True
    assert len(signed) == 2
    request = opener.requests[2]
    assert request.headers == {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer installation-token",
        "X-github-api-version": "2022-11-28",
        "User-agent": "engsys-vm-controller",
    }
    assert opener.requests[0].headers["Authorization"].startswith("Bearer ey")


def test_send_posts_json_and_handles_empty_replies(settings):
    url = "https://api.github.com/x"
    github, opener, _, _ = client(settings, {("POST", url): b""})
    assert github.send("POST", "/x", "t", {"a": 1}) is None
    assert opener.requests[0].data == b'{"a": 1}'
    assert opener.requests[0].headers["Content-type"] == "application/json"


@pytest.mark.parametrize(
    "reply,message,status",
    [
        (http_error(403), "GitHub returned 403 for GET /x.", 403),
        (urllib.error.URLError("down"), "could not be reached for GET /x", None),
        (b"{bad", "invalid JSON for GET /x", None),
    ],
)
def test_send_reports_failures(settings, reply, message, status):
    github, _, _, _ = client(settings, {("GET", "https://api.github.com/x"): reply})
    with pytest.raises(vm.ApiError, match=message) as raised:
        github.send("GET", "/x", "t")
    assert raised.value.status == status


def test_queued_lists_labelled_queued_jobs_once_by_id(settings):
    base = "https://api.github.com/repos/example-org"
    job = {
        "id": 11,
        "status": "queued",
        "labels": ["engsys-vm"],
        "created_at": "2026-12-22T00:00:05Z",
    }
    replies = {
        ("GET", f"{base}/app/actions/runs?status=queued&per_page=100&page=1"): {
            "workflow_runs": [{"id": 1}]
        },
        ("GET", f"{base}/app/actions/runs?status=in_progress&per_page=100&page=1"): {
            "workflow_runs": [{"id": 2}]
        },
        ("GET", f"{base}/tool/actions/runs?status=queued&per_page=100&page=1"): {
            "workflow_runs": []
        },
        ("GET", f"{base}/tool/actions/runs?status=in_progress&per_page=100&page=1"): {
            "workflow_runs": []
        },
        ("GET", f"{base}/app/actions/runs/1/jobs?filter=latest&per_page=100&page=1"): {
            "jobs": [
                job,
                job | {"id": 12, "labels": ["ubuntu-latest"]},
                job | {"id": 13, "status": "in_progress"},
            ]
        },
        ("GET", f"{base}/app/actions/runs/2/jobs?filter=latest&per_page=100&page=1"): {
            "jobs": [
                job,
                job | {"id": 14, "created_at": "2026-12-22T00:00:01Z"},
                {k: v for k, v in job.items() if k != "created_at"} | {"id": 15},
                job | {"id": 16, "created_at": None},
            ]
        },
    }
    github, _, _, _ = client(settings, replies)
    assert github.queued() == {11: START + 5, 14: START + 1, 15: None, 16: None}


def test_register_creates_a_single_use_runner_in_the_group(settings):
    base = "https://api.github.com/orgs/example-org/actions"
    replies = {
        ("GET", f"{base}/runner-groups?per_page=100&page=1"): {
            "runner_groups": [{"id": 3, "name": "Default"}, {"id": 9, "name": "engsys vm pool"}]
        },
        ("POST", f"{base}/runners/generate-jitconfig"): [
            {"runner": {"id": 41}, "encoded_jit_config": "abc"},
            {"runner": {"id": 42}, "encoded_jit_config": "def"},
        ],
    }
    github, opener, _, _ = client(settings, replies)
    assert github.register("engsys-vm-0-aa") == (41, "abc")
    assert github.register("engsys-vm-1-bb") == (42, "def")
    posted = [r for r in opener.requests if r.get_method() == "POST" and "jit" in r.full_url]
    assert json.loads(posted[0].data) == {
        "name": "engsys-vm-0-aa",
        "runner_group_id": 9,
        "labels": ["engsys-vm"],
        "work_folder": "_work",
    }
    groups = [r for r in opener.requests if "runner-groups" in r.full_url]
    assert len(groups) == 1


def test_register_requires_the_runner_group(settings):
    url = "https://api.github.com/orgs/example-org/actions/runner-groups?per_page=100&page=1"
    github, _, _, _ = client(settings, {("GET", url): {"runner_groups": []}})
    with pytest.raises(vm.ApiError, match="Runner group engsys vm pool does not exist") as caught:
        github.register("engsys-vm-0-aa")
    # A missing group is a definite refusal, not an unknown outcome.
    assert caught.value.status == 404


@pytest.mark.parametrize(
    "reply,expected", [({"busy": True}, True), ({"busy": False}, False), (http_error(404), None)]
)
def test_busy_reports_job_state_or_removal(settings, reply, expected):
    url = "https://api.github.com/orgs/example-org/actions/runners/5"
    github, _, _, _ = client(settings, {("GET", url): reply})
    assert github.busy(5) is expected


def test_busy_and_remove_raise_other_errors(settings):
    url = "https://api.github.com/orgs/example-org/actions/runners/5"
    github, _, _, _ = client(settings, {("GET", url): http_error(500), ("DELETE", url): b""})
    with pytest.raises(vm.ApiError, match="500"):
        github.busy(5)
    github.remove(5)
    for code in (404, 500):
        github, _, _, _ = client(settings, {("DELETE", url): http_error(code)})
        if code == 404:
            github.remove(5)
        else:
            with pytest.raises(vm.ApiError, match="500"):
                github.remove(5)


def test_runners_lists_only_vm_registrations(settings):
    url = "https://api.github.com/orgs/example-org/actions/runners?per_page=100&page=1"
    runners = [
        {"id": 1, "name": "engsys-vm-host-a_0-aa"},
        {"id": 2, "name": "engsys-vm-host-b_0-aa"},
        {"id": 3, "name": "engsys-ci"},
    ]
    github, _, _, _ = client(settings, {("GET", url): {"runners": runners}})
    assert github.runners() == {1: "engsys-vm-host-a_0-aa"}


@pytest.mark.parametrize("method", ["busy", "remove"])
def test_a_missing_installation_is_not_a_removed_runner(settings, method):
    github, _, _, _ = client(
        settings, {("GET", "https://api.github.com/orgs/example-org/installation"): http_error(404)}
    )
    with pytest.raises(vm.ApiError, match="404"):
        getattr(github, method)(5)


def test_pages_follows_full_pages_up_to_the_cap(settings):
    url = "https://api.github.com/orgs/example-org/actions/runners?per_page=100&page={}"
    full = {"runners": [{"id": 1}] * 100}
    github, opener, _, _ = client(
        settings, {("GET", url.format(1)): full, ("GET", url.format(2)): {"runners": [{}]}}
    )
    assert len(github.pages("/orgs/example-org/actions/runners", "runners")) == 101
    github, opener, _, _ = client(settings, {("GET", url.format(n)): full for n in range(1, 12)})
    assert len(github.pages("/orgs/example-org/actions/runners", "runners")) == 1000
    assert opener.requests[-1].full_url == url.format(vm.MAX_PAGES)
    url = "https://api.github.com/x?a=1&per_page=100&page=1"
    github, opener, _, _ = client(settings, {("GET", url): {"items": []}})
    assert github.pages("/x?a=1", "items") == []


def test_installation_token_is_scoped_to_the_controller(settings):
    url = "https://api.github.com/orgs/example-org/actions/runners/5"
    github, opener, _, _ = client(settings, {("GET", url): {"busy": False}})
    github.busy(5)
    assert json.loads(opener.requests[1].data) == {
        "repositories": ["app", "tool"],
        "permissions": {"actions": "read", "organization_self_hosted_runners": "write"},
    }


def test_send_reports_a_broken_http_response(settings):
    import http.client

    reply = http.client.IncompleteRead(b"")
    github, _, _, _ = client(settings, {("GET", "https://api.github.com/x"): reply})
    with pytest.raises(vm.ApiError, match="could not be reached"):
        github.send("GET", "/x", "t")


class FakeGitHub:
    """A Fleet. Jobs map to a queue time in ORG or to (organization, queue time); remote
    lists ORG's runners and remotes other organizations'."""

    def __init__(self, settings=None):
        self.settings = settings
        self.jobs = {}
        self.status = {}
        self.registered = []
        self.removed = []
        self.calls = []
        self.remote = {}
        self.remotes = {}
        self.fail = set()
        self.next_id = 100

    def queued(self):
        if "queued" in self.fail:
            return {}, [f"{ORG}: poll failed"]
        found = {}
        for job, value in self.jobs.items():
            found[job] = value if isinstance(value, tuple) else (ORG, value)
        return found, []

    def register(self, organization, name):
        self.calls.append(("register", organization))
        if "register" in self.fail or f"register:{organization}" in self.fail:
            raise vm.ApiError("no", 422)
        if "register-lost" in self.fail:
            raise vm.ApiError("timed out")
        self.next_id += 1
        self.registered.append(name)
        return self.next_id, f"config-{name}"

    def busy(self, organization, runner):
        self.calls.append(("busy", organization))
        if "busy" in self.fail:
            raise vm.ApiError("status down")
        return self.status.get(runner, False)

    def runners(self, organization):
        if "runners" in self.fail or f"runners:{organization}" in self.fail:
            raise vm.ApiError("list down")
        if organization.lower() == ORG:
            return dict(self.remote)
        return dict(self.remotes.get(organization.lower(), {}))

    def remove(self, organization, runner):
        self.calls.append(("remove", organization))
        if "remove" in self.fail:
            raise vm.ApiError("remove down")
        self.removed.append(runner)


class FakeLauncher:
    def __init__(self, state):
        self.state = state
        self.running = set()
        self.started = []
        self.sizes = []
        self.images = []
        self.drift = []
        self.stopped = []
        self.resident = {}
        self.disk = {}
        self.fail = set()
        self.results = {}

    def start(self, slot, name, config, memory_mib=8192, disk_gib=40, image=None):
        if "start" in self.fail:
            raise OSError("boot failed")
        saved = json.loads(self.state.read_text())["slots"]
        assert saved[str(slot)]["name"] == name and saved[str(slot)]["runner"] is not None
        self.started.append((slot, name, config))
        self.sizes.append((memory_mib, disk_gib))
        self.images.append(image)
        self.running.add(slot)

    def network_problems(self):
        if isinstance(self.drift, Exception):
            raise self.drift
        return list(self.drift)

    def active(self, slot):
        return slot in self.running

    def outcome(self, slot):
        if "outcome" in self.fail:
            raise OSError("unit query failed")
        return self.results.get(slot, "success")

    def stop(self, slot):
        if "stop" in self.fail:
            raise subprocess.CalledProcessError(1, "systemctl")
        self.stopped.append(slot)
        self.running.discard(slot)

    def resident_bytes(self, slot):
        return self.resident.get(slot, 0)

    def disk_bytes(self, slot):
        return self.disk.get(slot, 0)


def publish(path, limit, generated):
    path.write_text(json.dumps({"generated": generated, "limits": {"vm": limit}}))


@pytest.fixture
def make(settings, tmp_path):
    def build(**changes):
        github = FakeGitHub()
        state = tmp_path / "state.json"
        launcher = FakeLauncher(state)
        limits = tmp_path / "limits.json"
        publish(limits, 2, START)
        logs = []
        options = {
            "state": state,
            "limits": limits,
            "drain": tmp_path / "drain",
            "clock": lambda: START,
            "memory": lambda: 64 * GIB,
            "free_disk": lambda path: 1000 * GIB,
            "image_check": lambda path, digest: True,
            "log": logs.append,
        } | changes
        controller = vm.Controller(settings, github, launcher, **options)
        controller.passes = 1
        controller.swept = True
        return controller, github, launcher, logs

    return build


def slot(runner=5, index=0, started=START, **changes):
    values = {
        "runner": runner,
        "name": f"engsys-vm-host-a_{index}-aa",
        "organization": ORG,
        "started": started,
        "memory_mib": 8192,
        "disk_gib": 40,
        "idle_sec": 600,
        "lifetime_sec": 21600,
    } | changes
    return vm.Slot(**values)


def running(controller, launcher, index, runner, **changes):
    controller.slots[index] = slot(runner, index, **changes)
    launcher.running.add(index)


def test_start_records_the_name_registers_and_boots(make, monkeypatch):
    controller, github, launcher, logs = make()
    saved = []
    original = github.register

    def register(organization, name):
        saved.append(json.loads(controller.state.read_text())["slots"]["0"])
        return original(organization, name)

    github.register = register
    monkeypatch.setattr(vm.secrets, "token_hex", lambda size: "a1b2c3d4")
    assert controller.start(ORG) is True
    name = "engsys-vm-host-a_0-a1b2c3d4"
    assert saved[0]["name"] == name and saved[0]["runner"] is None
    assert github.registered == [name]
    assert launcher.started == [(0, name, f"config-{name}")]
    assert controller.slots == {0: slot(101, name=name)}
    assert vm.load_state(controller.state) == controller.slots
    assert controller.counters.starts == {"started": 1}
    assert logs == [f"Slot 0 started {name}."]
    assert controller.start(ORG) is True
    assert sorted(controller.slots) == [0, 1]
    assert controller.start(ORG) is False
    assert controller.counters.deferrals == {"limit": 1}


def test_start_pins_the_current_resources_and_deadlines(make, settings):
    controller, *_ = make()

    controller.settings = replace(
        settings, memory_mib=4096, disk_gib=20, idle_sec=60, lifetime_sec=120
    )
    controller.start(ORG)
    assert controller.launcher.sizes == [(4096, 20)]
    assert controller.launcher.images == [settings.image]
    record = controller.slots[0]
    assert (record.memory_mib, record.disk_gib, record.idle_sec, record.lifetime_sec) == (
        4096,
        20,
        60,
        120,
    )


def test_start_rechecks_admission_with_a_fresh_clock(make):
    times = [START + 16]
    controller, github, _, _ = make(clock=lambda: times[0])
    assert controller.start(ORG) is False
    assert controller.counters.deferrals == {"signal": 1}
    assert github.registered == []
    times[0] = START + 15
    assert controller.start(ORG) is True
    assert controller.slots[0].started == START + 15


def test_start_refuses_an_image_that_does_not_match(make):
    checked = []
    controller, github, launcher, logs = make(
        image_check=lambda path, digest: checked.append((path, digest)) and False
    )
    assert controller.start(ORG) is False
    assert checked == [(controller.settings.image, DIGEST)]
    assert github.registered == [] and launcher.started == []
    assert controller.counters.starts == {"image": 1}
    assert logs == ["The VM base image does not match ENGSYS_VM_IMAGE_SHA256."]


def test_start_forgets_the_slot_when_registration_fails(make):
    controller, github, launcher, logs = make()
    github.fail = {"register"}
    # Only this organization waits; the pass can still start another's VM.
    assert controller.start(ORG) is True
    assert controller.paused == {ORG: START + 60}
    assert controller.slots == {} and launcher.started == []
    assert vm.load_state(controller.state) == {}
    assert controller.counters.starts == {"register": 1}
    assert logs == ["Runner registration failed: no"]


def test_start_tears_down_a_vm_that_fails_to_boot(make):
    controller, github, launcher, logs = make()
    launcher.fail = {"start"}
    assert controller.start(ORG) is False
    assert controller.slots == {}
    assert github.removed == [101] and launcher.stopped == [0]
    assert controller.counters.starts == {"boot": 1}
    assert controller.counters.teardowns == {"boot": 1}
    assert logs == ["Slot 0 failed to boot: boot failed", "Slot 0 torn down: boot."]
    assert vm.load_state(controller.state) == {}


def test_admission_waits_for_the_slot_sweep(make):
    controller, *_ = make()
    controller.swept = False
    assert controller.admit(START) == "reconcile"


def test_admission_fails_closed_without_a_fresh_limit(make):
    controller, *_ = make()
    assert controller.admit(START) is None
    assert controller.admit(START + 15) is None
    assert controller.admit(START + 15.5) == "signal"
    assert controller.admit(START - 1) == "signal"
    for text in ("", "{}", '{"generated": 1, "limits": {}}', '{"generated": "x", "limits": 1}'):
        controller.limits.write_text(text)
        assert controller.admit(START) == "signal"
    controller.limits.write_text('{"generated": 1e400, "limits": {"vm": 1}}')
    assert controller.admit(START) == "signal"
    controller.limits.write_text('{"generated": ' + "9" * 400 + ', "limits": {"vm": 1}}')
    assert controller.admit(START) == "signal"
    for limit in (-1, 1.5, "1", None, True):
        publish(controller.limits, limit, START)
        assert controller.admit(START) == "signal"
    controller.limits.unlink()
    assert controller.admit(START) == "signal"


def test_admission_applies_the_governor_limit_to_live_vms(make):
    controller, _, launcher, _ = make()
    running(controller, launcher, 0, 1)
    publish(controller.limits, 1, START)
    assert controller.admit(START) == "limit"
    controller.slots[0].stopped = True
    assert controller.admit(START) is None
    controller.slots[0].stopped = False
    publish(controller.limits, 0, START)
    assert controller.admit(START) == "limit"
    publish(controller.limits, 5, START)
    assert controller.admit(START) is None
    running(controller, launcher, 1, 2)
    assert controller.admit(START) == "limit"


def test_admission_counts_live_vms_unused_memory(make):
    # Each VM counts its guest memory and the 1 GiB overhead.
    need = (8192 + 1024 + 6144) * MIB + (5120 * MIB - 3 * GIB)
    available = [need]
    controller, _, launcher, _ = make(memory=lambda: available[0])
    running(controller, launcher, 0, 1, memory_mib=4096)
    running(controller, launcher, 1, 2, stopped=True)
    launcher.resident[0] = 3 * GIB
    publish(controller.limits, 5, START)
    controller.settings = vm.Settings(**{**controller.settings.__dict__, "maximum": 3})
    assert controller.admit(START) is None
    available[0] -= 1
    assert controller.admit(START) == "memory"
    launcher.resident[0] = 9 * GIB
    available[0] = (8192 + 1024 + 6144) * MIB
    assert controller.admit(START) is None


def test_admission_counts_live_vms_disk_growth(make, settings):
    need = 40 * GIB + (20 * GIB - 5 * GIB) + settings.free_bytes
    free = [need]
    seen = []
    controller, _, launcher, _ = make(free_disk=lambda path: seen.append(path) or free[0])
    running(controller, launcher, 0, 1, disk_gib=20)
    launcher.disk[0] = 5 * GIB
    assert controller.admit(START) is None
    assert seen == [settings.image.parent]
    free[0] -= 1
    assert controller.admit(START) == "disk"
    launcher.disk[0] = 50 * GIB
    free[0] = 40 * GIB + settings.free_bytes
    assert controller.admit(START) is None


def test_observe_marks_assignment_and_tears_down_exited_vms(make):
    controller, github, launcher, _ = make()
    running(controller, launcher, 0, 5)
    running(controller, launcher, 1, 6)
    github.status = {5: True}
    controller.observe(START + 1)
    assert controller.slots[0].assigned and not controller.slots[1].assigned
    assert vm.load_state(controller.state)[0].assigned
    launcher.running.discard(0)
    controller.observe(START + 2)
    assert list(controller.slots) == [1]
    assert github.removed == [5] and launcher.stopped == [0]
    assert controller.counters.teardowns == {"exited": 1}


def test_observe_uses_each_vms_own_idle_time(make):
    controller, github, launcher, _ = make()
    running(controller, launcher, 0, 5, idle_sec=60)
    running(controller, launcher, 1, 6, idle_sec=60)
    github.status = {6: True}
    controller.observe(START + 59)
    assert sorted(controller.slots) == [0, 1]
    github.status = {}
    controller.observe(START + 60)
    assert list(controller.slots) == [1]
    assert controller.counters.teardowns == {"idle": 1}


def test_observe_does_not_treat_unknown_status_as_idle(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    github.fail = {"busy"}
    controller.observe(START + 600)
    assert list(controller.slots) == [0]
    assert logs[-1] == "Runner status for slot 0 is unavailable: status down"
    github.fail = set()
    controller.observe(START + 600)
    assert controller.slots == {}


def test_observe_enforces_each_vms_lifetime_even_without_github(make):
    controller, github, launcher, _ = make()
    running(controller, launcher, 0, 5, assigned=True, lifetime_sec=1000)
    github.fail = {"busy"}
    controller.observe(START + 999)
    assert list(controller.slots) == [0]
    controller.observe(START + 1000)
    assert controller.slots == {}
    assert controller.counters.teardowns == {"lifetime": 1}


def test_observe_stops_a_vm_after_its_registration_is_removed(make):
    controller, github, launcher, _ = make()
    running(controller, launcher, 0, 5, assigned=True)
    github.status = {5: None}
    controller.observe(START + 10)
    assert controller.slots[0].removed_at == START + 10
    controller.observe(START + 10 + vm.FINISH_GRACE_SEC - 1)
    assert controller.slots[0].removed_at == START + 10
    controller.observe(START + 10 + vm.FINISH_GRACE_SEC)
    assert controller.slots == {}
    assert controller.counters.teardowns == {"finished": 1}


def test_observe_leaves_a_pending_slot_to_reconciliation(make):
    controller, github, launcher, _ = make()
    controller.slots[0] = slot(None)
    controller.observe(START + 100000)
    assert list(controller.slots) == [0] and launcher.stopped == []
    controller.slots[0].stopped = True
    controller.observe(START + 1)
    assert controller.slots == {} and github.removed == []
    assert controller.counters.teardowns == {"retry": 1}


def test_reconcile_tears_down_a_pending_slot_github_never_registered(make):
    controller, github, launcher, _ = make()
    controller.slots[0] = slot(None)
    controller.reconcile()
    assert controller.slots == {} and launcher.stopped == [0] and github.removed == []
    assert controller.counters.teardowns == {"unregistered": 1}


def test_start_keeps_a_pending_slot_when_registration_outcome_is_unknown(make):
    controller, github, launcher, logs = make()
    github.fail = {"register-lost"}
    assert controller.start(ORG) is True
    assert controller.slots[0].runner is None and launcher.started == []
    assert vm.load_state(controller.state)[0].runner is None
    assert controller.counters.starts == {"register": 1}
    assert logs == [f"Runner registration outcome in {ORG} is unknown: timed out"]
    github.fail = set()
    github.jobs = {1: START}
    controller.passes = 5
    controller.tick(START + 1)
    assert controller.counters.teardowns == {"unregistered": 1}
    # The organization waits out its pause before it registers again.
    assert controller.slots == {} and controller.paused == {ORG: START + 60}
    controller.paused = {}
    controller.tick(START + 2)
    assert controller.slots[0].runner == 101


def test_start_cancels_when_the_limit_expires_or_a_stop_arrives_during_registration(make):
    times = [START]
    controller, github, launcher, logs = make(clock=lambda: times[0])
    original = github.register

    def slow(organization, name):
        times[0] = START + 16
        return original(organization, name)

    github.register = slow
    assert controller.start(ORG) is False
    assert launcher.started == [] and github.removed == [101] and controller.slots == {}
    assert controller.counters.deferrals == {"signal": 1}
    assert controller.counters.teardowns == {"cancelled": 1}
    times[0] = START

    def stopped(organization, name):
        controller.stopping = True
        return original(organization, name)

    github.register = stopped
    assert controller.start(ORG) is False
    assert launcher.started == [] and controller.slots == {}
    assert controller.counters.deferrals == {"signal": 1, "stopping": 1}


def test_start_counts_lifetime_from_boot(make):
    times = [START]
    controller, github, launcher, _ = make(clock=lambda: times[0])
    original = launcher.start

    def slow(*args):
        times[0] = START + 10
        original(*args)

    launcher.start = slow
    assert controller.start(ORG) is True
    assert controller.slots[0].started == START + 10
    assert vm.load_state(controller.state)[0].started == START + 10


def test_admission_with_exclude_ignores_the_slot_being_started(make):
    controller, _, launcher, _ = make()
    publish(controller.limits, 1, START)
    running(controller, launcher, 0, 5)
    assert controller.admit(START) == "limit"
    assert controller.admit(START, exclude=0) is None


def test_teardown_frees_the_slot_while_github_keeps_the_runner(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    name = controller.slots[0].name
    controller.save()
    github.fail = {"remove"}
    controller.teardown(0, "idle")
    # The VM is gone, so the slot is free at once; the registration waits for GitHub.
    assert controller.slots == {} and launcher.stopped == [0]
    assert vm.load_state(controller.state) == {}
    # The runner ID is kept, so the removal survives a restart with a new host ID.
    assert vm.load_orphans(controller.state) == {5: controller.settings.organization}
    assert logs[-2] == (
        f"Slot 0 is free; reconciliation removes runner {name} once GitHub allows it: remove down"
    )
    assert logs[-1] == "Slot 0 torn down: idle."
    assert controller.counters.teardowns == {"idle": 1}
    # Reconciliation retries it until GitHub allows it.
    controller.reconcile()
    assert logs[-1] == "Runner 5 remains registered: remove down"
    assert controller.orphans == {5: controller.settings.organization}
    # A listed orphan is not tried a second time as a stray in the same pass.
    github.remote = {5: name}
    controller.reconcile()
    assert logs.count("Runner 5 remains registered: remove down") == 2
    assert not [line for line in logs if line.startswith("Stray runner registration")]
    github.fail = set()
    github.remote = {}
    controller.reconcile()
    assert github.removed == [5] and controller.orphans == {}
    assert vm.load_orphans(controller.state) == {}


def test_orphans_of_another_organization_or_a_live_slot_wait(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 7)
    controller.orphans = {9: "old-org", 7: controller.settings.organization.upper()}
    controller.reconcile()
    # Kept for when the pool serves that organization again; a live runner is never removed.
    assert github.removed == [] and controller.orphans == {9: "old-org", 7: "EXAMPLE-ORG"}


def test_orphans_are_retried_when_the_runner_listing_fails(make):
    controller, github, launcher, logs = make()
    controller.orphans = {5: controller.settings.organization}
    github.fail = {"runners"}
    with pytest.raises(vm.ApiError):
        controller.reconcile()
    assert github.removed == [5] and controller.orphans == {}


def test_load_orphans_skips_bad_entries_and_refuses_a_bad_list(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps({"orphans": {"5": "org", "x": "org", "0": "org", "6": 7, "8": "bad owner!"}})
    )
    assert vm.load_orphans(path) == {5: "org"}
    for bad in (["5"], {"orphans": ["5"]}):
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError, match="invalid orphan list"):
            vm.load_orphans(path)


def test_load_orphans_reads_a_missing_or_old_state_as_empty(tmp_path):
    path = tmp_path / "state.json"
    assert vm.load_orphans(path) == {}
    path.write_text(json.dumps({"slots": {}}))
    assert vm.load_orphans(path) == {}


def test_an_unusable_orphan_list_is_ignored(make, tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"slots": {}, "orphans": ["5"]}))
    controller, github, launcher, logs = make()
    assert controller.orphans == {}
    assert logs[0].startswith("Ignored an unusable orphan list:")


def test_observe_reports_a_vm_that_died(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5, assigned=True)
    running(controller, launcher, 1, 6)
    running(controller, launcher, 2, 7)
    launcher.running.clear()
    launcher.results = {0: "oom-kill", 1: "exit-code"}
    github.status = {5: True, 6: False, 7: False}
    controller.observe(START + 60)
    assert "The VM in slot 0 died during a job: oom-kill." in logs
    assert "The VM in slot 1 died: exit-code." in logs
    assert not [line for line in logs if "slot 2 died" in line]
    assert controller.counters.deaths == {"oom-kill": 1, "exit-code": 1}
    assert controller.counters.teardowns == {"exited": 3} and controller.slots == {}


def test_a_death_is_reported_once_while_its_teardown_retries(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5, assigned=True)
    launcher.running.clear()
    launcher.results = {0: "oom-kill"}
    launcher.fail = {"stop"}
    controller.observe(START + 60)
    controller.observe(START + 75)
    assert controller.counters.deaths == {"oom-kill": 1}
    assert sum("died during a job" in line for line in logs) == 1
    launcher.fail = set()
    controller.observe(START + 90)
    assert controller.slots == {} and controller.reported == set()


def test_observe_tears_down_an_exited_vm_whose_result_is_unknown(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    launcher.running.clear()
    launcher.fail = {"outcome"}
    controller.observe(START + 60)
    assert "How slot 0 ended is unknown: unit query failed" in logs
    assert controller.counters.deaths == {} and controller.slots == {}


def test_draining_starts_no_vm_and_leaves_running_ones(make):
    controller, github, launcher, logs = make()
    publish(controller.limits, 5, START)
    running(controller, launcher, 0, 5)
    running(controller, launcher, 1, 6, assigned=True)
    github.status = {5: False, 6: True}
    github.jobs = {1: None, 2: None, 3: None}
    controller.drain.touch()
    controller.tick(START + 30)
    # An idle VM is not cut short: GitHub could hand it a job as it stops.
    assert sorted(controller.slots) == [0, 1] and launcher.stopped == []
    assert github.registered == [] and controller.counters.deferrals == {"draining": 1}
    assert logs.count("Draining: no new VMs; running and waiting VMs finish.") == 1
    controller.tick(START + 45)
    assert logs.count("Draining: no new VMs; running and waiting VMs finish.") == 1
    controller.drain.unlink()
    controller.tick(START + 60)
    # With the drain over, only the pool's own limit holds the start back.
    assert "Drain ended: starting VMs again." in logs
    assert controller.counters.deferrals == {"draining": 2, "limit": 1}


def test_a_stale_drain_request_is_ignored(make):
    controller, github, launcher, logs = make()
    controller.drain.write_text("tok")
    old = START - controller.settings.lifetime_sec - vm.DRAIN_STALE_SEC - 1
    os.utime(controller.drain, (old, old))
    assert controller.drain_requested() is False
    assert controller.drain_requested() is False
    assert logs.count(f"Ignored a stale drain request; remove {controller.drain}.") == 1
    # A VM that started with a longer lifetime keeps the request in force.
    ack = controller.drain.with_name("drain.ack")
    ack.write_text("tok")
    running(controller, launcher, 0, 5)
    controller.slots[0].lifetime_sec = controller.settings.lifetime_sec * 2
    assert controller.drain_requested() is True and ack.exists()
    del controller.slots[0]
    # Once stale, the confirmation is withdrawn before any start.
    assert controller.drain_requested() is False and not ack.exists()
    os.utime(controller.drain, (START, START))
    assert controller.drain_requested() is True and controller.drain_token == "tok"


def test_acknowledge_writes_the_token_only_while_draining(make, tmp_path):
    controller, github, launcher, logs = make()
    ack = tmp_path / "ack"
    controller.drain.write_text("tok\n")
    controller.drain_requested()
    vm.acknowledge(controller, ack)
    assert ack.read_text() == "tok"
    controller.drain.unlink()
    controller.drain_requested()
    vm.acknowledge(controller, ack)
    assert not ack.exists()
    vm.acknowledge(controller, tmp_path / "missing" / "ack")
    controller.drain.write_text("tok")
    controller.drain_requested()
    vm.acknowledge(controller, tmp_path / "missing" / "ack")
    assert logs[-1].startswith("The drain was not confirmed:")


def test_a_drain_that_begins_during_registration_cancels_the_boot(make):
    controller, github, launcher, logs = make()
    original = github.register

    def register(organization, name):
        controller.drain.touch()
        return original(organization, name)

    github.register = register
    assert controller.start(ORG) is False
    assert controller.counters.deferrals == {"draining": 1}
    assert controller.counters.teardowns == {"cancelled": 1}


def test_teardown_keeps_the_slot_when_the_vm_does_not_stop(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    launcher.fail = {"stop"}
    controller.teardown(0, "idle")
    assert not controller.slots[0].stopped and github.removed == []
    assert logs[-1].startswith("Teardown of slot 0 (idle) will be retried: ")


def test_tick_starts_one_vm_per_unserved_job(make):
    controller, github, launcher, _ = make()
    github.jobs = {1: START + 3, 2: START + 5, 3: None}
    publish(controller.limits, 5, START)
    controller.settings = vm.Settings(**{**controller.settings.__dict__, "maximum": 5})
    controller.tick(START + 10)
    assert sorted(controller.slots) == [0, 1, 2]
    assert controller.demand == 3 and controller.oldest == START + 3
    controller.tick(START + 20)
    assert len(github.registered) == 3
    github.status = {101: True}
    controller.tick(START + 30)
    assert len(github.registered) == 4
    controller.slots[1].removed_at = START
    controller.slots[2].stopped = True
    github.jobs = {9: None}
    controller.tick(START + 40)
    assert controller.oldest is None and controller.demand == 1


def test_tick_stops_starting_on_deferral_failure_or_stop_request(make):
    controller, github, _, _ = make(memory=lambda: 0)
    github.jobs = {1: START, 2: START}
    controller.tick(START + 1)
    assert controller.slots == {}
    assert controller.counters.deferrals == {"memory": 1}
    controller, github, _, _ = make()
    github.jobs = {1: START, 2: START}
    github.fail = {"register"}
    controller.tick(START + 1)
    assert controller.counters.starts == {"register": 1}
    controller, github, _, _ = make()
    github.jobs = {1: START}
    controller.stopping = True
    controller.tick(START + 1)
    assert github.registered == []


def test_sweep_stops_unrecorded_slots_and_gates_admission(make):
    controller, _, launcher, logs = make()
    controller.swept = False
    running(controller, launcher, 3, 5)
    launcher.fail = {"stop"}
    controller.sweep()
    assert not controller.swept
    assert len(logs) == 15
    assert logs[0].startswith("Slot 0 cleanup failed; starts wait for it: ")
    launcher.fail = set()
    controller.sweep()
    assert controller.swept
    assert launcher.stopped == [i for i in range(16) if i != 3]


def test_reconcile_adopts_pending_and_removes_untracked_registrations(make):
    controller, github, launcher, logs = make()
    controller.slots[0] = slot(None)
    running(controller, launcher, 1, 6)
    github.remote = {
        41: "engsys-vm-host-a_0-aa",
        6: "engsys-vm-host-a_1-aa",
        9: "engsys-vm-host-a_2-old",
        10: "engsys-vm-host-a_3-old",
    }
    original = github.remove

    def remove(organization, runner):
        if runner == 10:
            raise vm.ApiError("busy runner")
        original(organization, runner)

    github.remove = remove
    controller.reconcile()
    assert controller.slots[0].runner == 41
    assert vm.load_state(controller.state)[0].runner == 41
    assert github.removed == [9]
    assert logs == [
        "Removed stray runner registration engsys-vm-host-a_2-old.",
        "Stray runner registration engsys-vm-host-a_3-old remains: busy runner",
    ]


def test_tick_sweeps_and_reconciles_periodically_and_survives_failures(make):
    controller, github, launcher, logs = make()
    controller.passes = 0
    controller.swept = False
    github.remote = {9: "engsys-vm-host-a_1-old"}
    github.fail = {"runners"}
    github.jobs = {1: START}
    controller.tick(START)
    assert logs[0] == "Reconciliation failed: example-org: list down"
    assert len(launcher.stopped) == 16
    assert list(controller.slots) == [0]
    github.fail = set()
    for _ in range(vm.RECONCILE_EVERY - 1):
        controller.tick(START)
    assert github.removed == [] and len(launcher.stopped) == 16
    controller.tick(START)
    assert github.removed == [9] and len(launcher.stopped) == 31


def test_tick_retries_a_failed_sweep_on_every_pass(make):
    controller, _, launcher, _ = make()
    controller.swept = False
    controller.tick(START)
    assert controller.swept and len(launcher.stopped) == 16


def test_shutdown_stops_every_vm_before_removing_registrations(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    running(controller, launcher, 2, 6)
    order = []
    launcher.stop = lambda index: order.append(("stop", index))
    github.remove = lambda organization, runner: order.append(("remove", runner))
    controller.shutdown()
    assert order[-4:] == [("stop", 0), ("stop", 2), ("remove", 5), ("remove", 6)]
    assert sorted(i for _, i in order[:-4]) == [i for i in range(16) if i not in (0, 2)]
    assert controller.slots == {}
    assert controller.counters.teardowns == {"stopped": 2}


def test_shutdown_keeps_going_when_a_vm_does_not_stop(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    running(controller, launcher, 1, 6)
    original = launcher.stop

    def stop(index):
        if index == 0:
            raise OSError("stuck")
        original(index)

    launcher.stop = stop
    controller.shutdown()
    assert list(controller.slots) == [0]
    assert logs[0] == "Slot 0 did not stop: stuck"
    assert github.removed == [6]


def test_unusable_state_starts_empty_so_the_sweep_cleans_up(make, tmp_path):
    (tmp_path / "state.json").write_text('{"slots": []}')
    controller, _, _, logs = make()
    assert controller.slots == {}
    assert logs[0].startswith("Ignored an unusable VM state file:")


def test_load_state_reads_saved_slots(tmp_path):
    path = tmp_path / "state.json"
    assert vm.load_state(path) == {}
    saved = slot(None, assigned=True, removed_at=START + 1, stopped=True)
    vm.write_atomic(path, json.dumps({"slots": {"15": saved.__dict__}}))
    assert vm.load_state(path) == {15: saved}
    assert oct(path.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize(
    "index,change",
    [
        ("2", {"runner": "5"}),
        ("2", {"runner": True}),
        ("2", {"runner": 0}),
        ("2", {"name": "other"}),
        ("2", {"name": 7}),
        ("2", {"started": "1797897600"}),
        ("2", {"started": float("nan")}),
        ("2", {"started": float("inf")}),
        ("2", {"started": 10**400}),
        ("2", {"assigned": 1}),
        ("2", {"stopped": None}),
        ("2", {"removed_at": "1"}),
        ("2", {"removed_at": float("nan")}),
        ("2", {"memory_mib": 0}),
        ("2", {"disk_gib": 1.5}),
        ("2", {"idle_sec": None}),
        ("2", {"lifetime_sec": -1}),
        ("2", {"extra": 1}),
        ("16", {}),
        ("-1", {}),
        ("02x", {}),
    ],
)
def test_load_state_rejects_invalid_slots(tmp_path, index, change):
    path = tmp_path / "state.json"
    record = slot(5).__dict__ | change
    path.write_text(json.dumps({"slots": {index: record}}))
    with pytest.raises(ValueError, match="invalid slot"):
        vm.load_state(path)


@pytest.mark.parametrize("text", ["[]", '{"slots": []}', "{}", '{"slots": {"1": []}}'])
def test_load_state_rejects_invalid_tables(tmp_path, text):
    path = tmp_path / "state.json"
    path.write_text(text)
    with pytest.raises(ValueError, match="slot"):
        vm.load_state(path)


def test_meminfo_reads_named_fields(tmp_path):
    (tmp_path / "meminfo").write_text("MemTotal:  4096 kB\nMemAvailable:   2048 kB\n")
    assert vm.available_bytes(tmp_path) == 2048 * 1024
    assert vm.meminfo("MemTotal", tmp_path) == 4096 * 1024
    with pytest.raises(ValueError, match="SwapTotal is missing"):
        vm.meminfo("SwapTotal", tmp_path)


def test_image_matches_checks_the_whole_file(tmp_path):
    image = tmp_path / "base.qcow2"
    data = os.urandom((1 << 20) + 7)
    image.write_bytes(data)
    assert vm.image_matches(image, hashlib.sha256(data).hexdigest())
    assert not vm.image_matches(image, hashlib.sha256(data[:-1]).hexdigest())
    assert not vm.image_matches(tmp_path / "missing", hashlib.sha256(b"").hexdigest())


def test_metrics_report_demand_outcomes_and_image_age(make, tmp_path, settings):
    from dataclasses import replace

    image = tmp_path / "base.qcow2"
    image.write_bytes(b"x")
    os.utime(image, (START - 100, START - 100))
    controller, *_ = make()
    controller.settings = replace(settings, image=image)
    controller.slots[0] = slot(1, assigned=True)
    controller.slots[1] = slot(2)
    # A stopped slot waits only for its teardown: it is neither running nor busy.
    controller.slots[2] = slot(3, assigned=True, stopped=True)
    controller.demand, controller.oldest = 3, START + 0.25
    controller.draining = True
    controller.counters.starts = {"started": 2, "boot": 1}
    controller.counters.deferrals = {"memory": 4}
    controller.counters.teardowns = {"idle": 1}
    controller.counters.deaths = {"oom-kill": 1}
    controller.counters.poll_errors = 2
    text = controller.metrics(START + 0.5)
    samples = [line for line in text.splitlines() if not line.startswith("#")]
    assert samples == [
        "engsys_vm_generated_timestamp_seconds 1797897600.5",
        "engsys_vm_running 2",
        "engsys_vm_busy 1",
        "engsys_vm_draining 1",
        "engsys_vm_demand 3",
        "engsys_vm_oldest_demand_timestamp_seconds 1797897600.25",
        'engsys_vm_starts_total{outcome="boot"} 1',
        'engsys_vm_starts_total{outcome="started"} 2',
        'engsys_vm_deferrals_total{reason="memory"} 4',
        'engsys_vm_teardowns_total{reason="idle"} 1',
        'engsys_vm_deaths_total{result="oom-kill"} 1',
        "engsys_vm_poll_errors_total 2",
        "engsys_vm_image_age_seconds 100.5",
    ]
    assert "# TYPE engsys_vm_starts_total counter" in text
    assert "# TYPE engsys_vm_demand gauge" in text
    assert "# HELP engsys_vm_running VMs that are booting or running." in text
    controller.oldest = None
    image.unlink()
    names = [line.split()[0] for line in controller.metrics(START).splitlines() if line[0] != "#"]
    assert "engsys_vm_oldest_demand_timestamp_seconds" not in names
    assert "engsys_vm_image_age_seconds" not in names
    assert "engsys_vm_running" in names


def write_settings(path, values=VALUES):
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))


@pytest.fixture
def loop(tmp_path, monkeypatch):
    path = tmp_path / "settings.env"
    write_settings(path)
    handlers = {}
    monkeypatch.setattr(
        vm.signal, "signal", lambda number, handler: handlers.update({number: handler})
    )
    monkeypatch.setattr(vm, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(vm, "LIMITS", tmp_path / "limits.json")
    monkeypatch.setattr(vm, "DRAIN", tmp_path / "drain")
    monkeypatch.setattr(vm, "DRAIN_ACK", tmp_path / "drain.ack")
    clients = []

    def client(settings):
        fake = FakeGitHub(settings)
        clients.append(fake)
        return fake

    launcher = FakeLauncher(tmp_path / "state.json")

    def go(sleep, passes=None, total=ENOUGH, output=None, disk=ENOUGH_DISK):
        vm.run(
            path,
            output or tmp_path / "out.prom",
            launcher,
            clock=lambda: START,
            sleep=sleep,
            passes=passes,
            client=client,
            total=lambda: total,
            disk=lambda folder: disk,
        )

    return SimpleNamespace(
        path=path, handlers=handlers, clients=clients, launcher=launcher, go=go, tmp=tmp_path
    )


def test_run_polls_publishes_metrics_and_reloads(loop):
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            write_settings(loop.path, VALUES | {"ENGSYS_VM_POLL_SEC": "30"})
            loop.handlers[signal.SIGHUP]()
        if len(sleeps) == 2:
            loop.clients[-1].fail = {"queued"}
            loop.path.write_text("bad\n")
            loop.handlers[signal.SIGHUP]()

    loop.go(sleep, passes=3)
    assert sleeps == [15, 30, 30]
    assert [c.settings.poll_sec for c in loop.clients] == [15, 30]
    text = (loop.tmp / "out.prom").read_text()
    assert "engsys_vm_poll_errors_total 1" in text
    assert oct((loop.tmp / "out.prom").stat().st_mode & 0o777) == "0o644"


def test_run_reports_the_drain_in_its_metrics(loop):
    seen = []
    acks = []

    def sleep(seconds):
        seen.append("engsys_vm_draining 1" in (loop.tmp / "out.prom").read_text().splitlines())
        ack = loop.tmp / "drain.ack"
        acks.append(ack.read_text() if ack.exists() else None)
        if len(seen) == 1:
            (loop.tmp / "drain").write_text("tok")
        if len(seen) == 2:
            # A reload does not end a drain the installer owns.
            loop.handlers[signal.SIGHUP]()
        if len(seen) == 3:
            (loop.tmp / "drain").unlink()

    loop.go(sleep, passes=4)
    assert seen == [False, True, True, False]
    assert acks == [None, "tok", "tok", None]
    assert signal.SIGUSR1 not in loop.handlers


def test_reload_keeps_the_memory_overhead(loop, capsys):
    def sleep(seconds):
        write_settings(loop.path, VALUES | {"ENGSYS_VM_MEMORY_OVERHEAD_MIB": "2048"})
        loop.handlers[signal.SIGHUP]()

    loop.go(sleep, passes=2)
    assert loop.clients[-1].settings.overhead_mib == 1024
    assert "Kept the memory overhead: it changes only on a restart." in capsys.readouterr().err


@pytest.mark.parametrize(
    ("image", "kept"),
    [("/srv/example-ci/vm/next.qcow2", False), ("/srv/example-ci/other/next.qcow2", True)],
)
def test_reload_takes_a_new_image_only_from_the_same_folder(loop, capsys, image, kept):
    def sleep(seconds):
        values = {"ENGSYS_VM_IMAGE": image, "ENGSYS_VM_IMAGE_SHA256": "b" * 64}
        write_settings(loop.path, VALUES | values | {"ENGSYS_VM_MAX": "1"})
        loop.handlers[signal.SIGHUP]()

    loop.go(sleep, passes=2)
    settings = loop.clients[-1].settings
    expected = (VALUES["ENGSYS_VM_IMAGE"], DIGEST) if kept else (image, "b" * 64)
    assert (str(settings.image), settings.image_sha256) == expected
    # The other changed settings apply either way.
    assert settings.maximum == 1
    assert ("Kept the image" in capsys.readouterr().err) is kept


def test_run_keeps_the_client_when_reloaded_settings_are_unchanged(loop):
    loop.go(lambda seconds: loop.handlers[signal.SIGHUP](), passes=2)
    assert len(loop.clients) == 1


def test_reload_refuses_a_new_owner_while_vms_run(loop):
    def sleep(seconds):
        loop.launcher.running.add(0)
        write_settings(loop.path, VALUES | {"ENGSYS_VM_HOST_ID": "host-b"})
        loop.handlers[signal.SIGHUP]()

    (loop.tmp / "state.json").write_text(json.dumps({"slots": {"0": slot(5).__dict__}}))
    loop.launcher.running.add(0)
    loop.go(sleep, passes=2)
    assert len(loop.clients) == 1


def test_reload_accepts_a_new_owner_when_no_vm_runs(loop):
    def sleep(seconds):
        write_settings(
            loop.path,
            VALUES | {"ENGSYS_VM_ORGANIZATION": "other-org", "ENGSYS_VM_REPOSITORIES": "app"},
        )
        loop.handlers[signal.SIGHUP]()

    loop.go(sleep, passes=2)
    assert [c.settings.organization for c in loop.clients] == ["example-org", "other-org"]


def test_run_refuses_a_pool_larger_than_memory(loop):
    with pytest.raises(vm.SettingsError, match="exceeds memory"):
        loop.go(lambda s: None, passes=1, total=GIB)


def test_run_refuses_a_pool_larger_than_its_disk(loop):
    with pytest.raises(vm.SettingsError, match="exceeds the size"):
        loop.go(lambda s: None, passes=1, disk=80 * GIB)


def test_reload_keeps_the_previous_settings_when_the_pool_outgrows_its_disk(loop):
    def sleep(seconds):
        write_settings(loop.path, VALUES | {"ENGSYS_VM_DISK_GIB": "60"})
        loop.handlers[signal.SIGHUP]()

    loop.go(sleep, passes=2, disk=100 * GIB)
    assert len(loop.clients) == 1


def test_reload_measures_the_real_filesystem_by_default(tmp_path, monkeypatch, settings):
    path = tmp_path / "settings.env"
    write_settings(path, VALUES | {"ENGSYS_VM_DISK_GIB": "60"})
    seen = []
    monkeypatch.setattr(
        vm.shutil, "disk_usage", lambda folder: seen.append(folder) or SimpleNamespace(total=GIB)
    )
    logs = []
    controller = SimpleNamespace(settings=settings, slots={}, orphans={}, log=logs.append)
    vm.reload_settings(controller, path, lambda: ENOUGH, lambda fresh: None)
    assert seen == [Path("/srv/example-ci/vm")]
    assert controller.settings is settings
    assert logs == [
        "Kept the previous settings: ENGSYS_VM_MAX x ENGSYS_VM_DISK_GIB + ENGSYS_FREE_BYTES "
        "exceeds the size of the VM overlays' filesystem."
    ]


def test_reload_rejects_a_pool_larger_than_memory(loop):
    def sleep(seconds):
        write_settings(loop.path, VALUES | {"ENGSYS_VM_MAX": "16"})
        loop.handlers[signal.SIGHUP]()

    loop.go(sleep, passes=2)
    assert len(loop.clients) == 1


def test_sigterm_while_waiting_stops_and_tears_down(loop):
    (loop.tmp / "state.json").write_text(json.dumps({"slots": {"1": slot(7, 1).__dict__}}))
    loop.launcher.running.add(1)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        loop.handlers[signal.SIGTERM]()
        raise AssertionError("the stop request should interrupt the wait")

    loop.go(sleep)
    assert sleeps == [15]
    assert loop.clients[0].removed == [7] and 1 not in loop.launcher.running


def test_sigterm_during_a_pass_finishes_it_without_waiting(loop):
    (loop.tmp / "state.json").write_text(json.dumps({"slots": {"1": slot(7, 1).__dict__}}))
    loop.launcher.running.add(1)

    def busy(runner):
        loop.handlers[signal.SIGTERM]()
        return True

    sleeps = []
    original = FakeGitHub.busy
    FakeGitHub.busy = lambda self, organization, runner: busy(runner)
    try:
        loop.go(sleeps.append)
    finally:
        FakeGitHub.busy = original
    assert sleeps == []
    assert loop.clients[0].removed == [7]
    assert (loop.tmp / "out.prom").exists()


def test_run_survives_a_metrics_write_failure(loop):
    output = loop.tmp / "missing" / "out.prom"
    loop.go(lambda s: None, passes=2, output=output)
    assert not output.exists()


def test_main_builds_the_launcher_only_when_vms_are_enabled(tmp_path, monkeypatch, capsys):
    path = tmp_path / "settings.env"
    write_settings(path)
    output = str(tmp_path / "out.prom")
    assert vm.main(["--settings", str(path), output]) == 2
    assert "set ENGSYS_VM_ENABLED=true" in capsys.readouterr().err
    write_settings(path, VALUES | {"ENGSYS_VM_ENABLED": "true"})
    built, calls = [], []
    launcher = FakeLauncher(tmp_path / "state.json")
    monkeypatch.setattr(vm, "run", lambda *args: calls.append(args))
    assert (
        vm.main(["--settings", str(path), output], build=lambda v: built.append(v) or launcher) == 0
    )
    assert built[0]["ENGSYS_VM_ENABLED"] == "true"
    assert calls == [(path, tmp_path / "out.prom", launcher)]

    def refuse(values):
        raise ValueError("ENGSYS_VM_GROUP is wrong")

    assert vm.main(["--settings", str(path), output], build=refuse) == 1
    assert "VM controller stopped: ENGSYS_VM_GROUP is wrong" in capsys.readouterr().err
    assert vm.main(["--settings", str(tmp_path / "missing.env"), output]) == 1


def test_default_launcher_uses_the_qemu_launcher(monkeypatch):
    from install import vm_launcher

    monkeypatch.setattr(vm_launcher, "build", lambda values: ("built", values))
    assert vm.default_launcher({"a": "1"}) == ("built", {"a": "1"})


def test_main_reports_bad_settings(tmp_path, monkeypatch, capsys):
    path = tmp_path / "settings.env"
    write_settings(path, VALUES | {"ENGSYS_VM_MAX": "0"})
    launcher = FakeLauncher(tmp_path / "state.json")
    assert vm.main(["--settings", str(path), str(tmp_path / "out.prom")], launcher) == 1
    assert "VM controller stopped: Set ENGSYS_VM_MAX" in capsys.readouterr().err
    calls = []
    monkeypatch.setattr(vm, "run", lambda *args: calls.append(args))
    assert vm.main(["--settings", str(path), str(tmp_path / "out.prom")], launcher) == 0
    assert calls == [(path, tmp_path / "out.prom", launcher)]


def test_sign_rs256_reports_a_timeout(monkeypatch):
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired("openssl", 30)

    monkeypatch.setattr(vm.subprocess, "run", hang)
    with pytest.raises(vm.ApiError, match="could not sign a token: "):
        vm.sign_rs256(Path("/k.pem"), b"data")


def test_reconcile_keeps_stray_registrations_until_the_sweep_succeeds(make):
    controller, github, _, _ = make()
    controller.swept = False
    github.remote = {9: "engsys-vm-host-a_2-old"}
    controller.reconcile()
    assert github.removed == []
    controller.swept = True
    controller.reconcile()
    assert github.removed == [9]


def test_a_second_sigterm_does_not_interrupt_shutdown(loop):
    (loop.tmp / "state.json").write_text(json.dumps({"slots": {"1": slot(7, 1).__dict__}}))
    loop.launcher.running.add(1)
    original = loop.launcher.stop

    def stop(index):
        loop.handlers[signal.SIGTERM]()
        original(index)

    loop.launcher.stop = stop

    def sleep(seconds):
        loop.handlers[signal.SIGTERM]()

    loop.go(sleep)
    assert loop.clients[0].removed == [7]


def test_observe_skips_a_slot_whose_vm_status_is_unavailable(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    running(controller, launcher, 1, 6)
    launcher.running.discard(1)

    def active(index):
        if index == 0:
            raise OSError("unit query failed")
        return index in launcher.running

    launcher.active = active
    controller.observe(START + 1)
    assert list(controller.slots) == [0]
    assert logs[0] == "VM status for slot 0 is unavailable: unit query failed"


def test_a_failing_status_probe_still_enforces_the_lifetime(make):
    controller, github, launcher, _ = make()
    running(controller, launcher, 0, 5, lifetime_sec=100)

    def active(index):
        raise OSError("unit query failed")

    launcher.active = active
    controller.observe(START + 99)
    assert list(controller.slots) == [0]
    controller.observe(START + 100)
    assert controller.slots == {} and github.removed == [5]
    assert controller.counters.teardowns == {"lifetime": 1}


def test_a_server_error_during_registration_keeps_the_pending_slot(make):
    controller, github, _, logs = make()

    def fail(organization, name):
        raise vm.ApiError("bad gateway", 502)

    github.register = fail
    assert controller.start(ORG) is True
    assert controller.slots[0].runner is None and controller.paused == {ORG: START + 60}
    assert logs == [f"Runner registration outcome in {ORG} is unknown: bad gateway"]


def test_a_stop_during_admission_checks_cancels_the_boot(make):
    controller, github, launcher, _ = make()
    original = controller.memory
    calls = []

    def memory():
        calls.append(1)
        if len(calls) == 2:
            controller.stopping = True
        return original()

    controller.memory = memory
    assert controller.start(ORG) is False
    assert launcher.started == [] and github.removed == [101]
    assert controller.counters.deferrals == {"stopping": 1}


def test_shutdown_finds_and_removes_unconfirmed_registrations(make):
    controller, github, launcher, logs = make()
    controller.slots[0] = slot(None)
    github.remote = {41: "engsys-vm-host-a_0-aa"}
    controller.shutdown()
    assert controller.slots == {} and github.removed == [41]
    controller.slots[0] = slot(None)
    github.fail = {"runners"}
    controller.shutdown()
    assert "Reconciliation failed: example-org: list down" in logs
    assert controller.slots == {}


def test_guard_stops_every_vm_and_starts_when_the_network_drifts(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    running(controller, launcher, 1, 6)
    launcher.drift = ["The VM firewall tables changed."]
    github.jobs = {1: START}
    controller.tick(START + 1)
    assert controller.slots == {} and sorted(github.removed) == [5, 6]
    assert controller.counters.teardowns == {"network": 2}
    assert controller.counters.deferrals == {"network": 1}
    assert logs.count("VM network: The VM firewall tables changed.") == 1
    controller.tick(START + 2)
    assert logs.count("VM network: The VM firewall tables changed.") == 1
    launcher.drift = []
    controller.tick(START + 3)
    assert "VM network: restored." in logs and list(controller.slots) == [0]


def test_guard_treats_a_failed_check_as_drift_and_skips_stopped_slots(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5, stopped=True)
    launcher.drift = OSError("nft missing")
    github.fail = {"remove"}
    controller.guard()
    assert controller.drift == ["The VM network could not be checked: nft missing"]
    # The stopped slot is not stopped again, and its registration is left to reconciliation.
    assert launcher.stopped == [] and controller.slots == {}


def test_guard_ignores_a_single_transient_failure(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    answers = [["The inet VM table is missing."], []]
    launcher.network_problems = lambda: answers.pop(0)
    controller.guard()
    assert controller.drift == [] and list(controller.slots) == [0] and logs == []


def test_guard_stops_every_vm_before_any_api_call(make):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    running(controller, launcher, 1, 6)
    launcher.drift = ["The inet VM table is missing."]
    order = []
    original = launcher.stop

    def stop(index):
        order.append(("stop", index))
        if index == 1:
            raise OSError("stuck")
        original(index)

    launcher.stop = stop
    github.remove = lambda organization, runner: order.append(("remove", runner))
    controller.guard()
    assert order == [("stop", 0), ("stop", 1), ("remove", 5)]
    assert "Slot 1 did not stop: stuck" in logs and list(controller.slots) == [1]


def test_parse_refuses_an_image_in_a_home_directory():
    for path in ("/home/ci/base.qcow2", "/root/base.qcow2", "/run/user/1000/base.qcow2"):
        with pytest.raises(vm.SettingsError, match="outside home directories"):
            vm.parse(VALUES | {"ENGSYS_VM_IMAGE": path})


# Several organizations.

MULTI = VALUES | {"ENGSYS_VM_REPOSITORIES": "example-org/app, Other-Org/site,other-org/Lib,tool"}


def test_parse_reads_repositories_of_several_organizations():
    settings = vm.parse(MULTI)
    assert settings.repositories == (
        ("example-org", "app"),
        ("Other-Org", "site"),
        ("Other-Org", "Lib"),
        ("example-org", "tool"),
    )
    assert settings.organizations == ("example-org", "Other-Org")
    assert settings.repositories_of("other-org") == ["site", "Lib"]
    assert settings.legacy_owner == "example-org"


def test_the_default_organization_is_optional_when_every_repository_names_one():
    values = {k: v for k, v in MULTI.items() if k != "ENGSYS_VM_ORGANIZATION"}
    values["ENGSYS_VM_REPOSITORIES"] = "example-org/app,other-org/site"
    settings = vm.parse(values)
    assert settings.organization == "" and settings.organizations == ("example-org", "other-org")
    # Records from before slots named their organization cannot be attributed.
    assert settings.legacy_owner is None
    values["ENGSYS_VM_REPOSITORIES"] = "other-org/site,OTHER-ORG/lib"
    assert vm.parse(values).legacy_owner == "other-org"
    values["ENGSYS_VM_REPOSITORIES"] = "other-org/site,lib"
    with pytest.raises(vm.SettingsError, match="as organization/name, or set"):
        vm.parse(values)


def test_each_client_asks_for_its_own_organizations_repositories():
    settings = vm.parse(MULTI)
    opener = Opener(
        {
            ("GET", "https://api.github.com/orgs/Other-Org/installation"): {"id": 78},
            ("POST", "https://api.github.com/app/installations/78/access_tokens"): TOKEN,
            ("GET", "https://api.github.com/orgs/Other-Org/actions/runners/5"): {"busy": False},
        }
    )
    github = vm.GitHub(settings, "Other-Org", opener=opener, sign=lambda key, data: b"s")
    assert github.busy(5) is False
    assert json.loads(opener.requests[1].data)["repositories"] == ["site", "Lib"]


class Client:
    def __init__(self, settings, organization):
        self.organization = organization
        self.calls = []
        self.fail = False

    def queued(self):
        if self.fail:
            raise vm.ApiError("down")
        return {len(self.organization): START}

    def register(self, name):
        self.calls.append(("register", name))
        return 1, "config"

    def busy(self, runner):
        self.calls.append(("busy", runner))
        return True

    def runners(self):
        return {runner: "name" for runner in (1, 2)}

    def remove(self, runner):
        self.calls.append(("remove", runner))


def test_fleet_routes_each_call_to_the_organizations_client():
    fleet = vm.Fleet(vm.parse(MULTI), Client)
    assert list(fleet.clients) == ["example-org", "other-org"]
    assert fleet.register("OTHER-org", "n") == (1, "config")
    assert fleet.busy("other-org", 3) is True
    assert fleet.runners("example-org") == {1: "name", 2: "name"}
    fleet.remove("Other-Org", 4)
    assert fleet.clients["other-org"].calls == [("register", "n"), ("busy", 3), ("remove", 4)]
    assert fleet.clients["example-org"].calls == []
    with pytest.raises(vm.ApiError, match="does not serve gone-org"):
        fleet.busy("gone-org", 1)


def test_fleet_polls_every_organization_despite_a_failure():
    fleet = vm.Fleet(vm.parse(MULTI), Client)
    assert fleet.queued() == ({11: ("example-org", START), 9: ("Other-Org", START)}, [])
    fleet.clients["example-org"].fail = True
    assert fleet.queued() == ({9: ("Other-Org", START)}, ["example-org: down"])


def test_the_default_client_is_a_fleet_of_github_clients():
    fleet = vm.Fleet(vm.parse(MULTI))
    assert [type(c) for c in fleet.clients.values()] == [vm.GitHub, vm.GitHub]
    assert [c.organization for c in fleet.clients.values()] == ["example-org", "Other-Org"]


@pytest.fixture
def multi(make, tmp_path):
    def build(**changes):
        controller, github, launcher, logs = make(**changes)
        controller.settings = vm.parse(MULTI)
        return controller, github, launcher, logs

    return build


def test_state_from_before_slots_named_an_organization_gets_the_legacy_owner(tmp_path):
    record = {k: v for k, v in slot(5).__dict__.items() if k != "organization"}
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"slots": {"0": record}}))
    assert vm.load_state(path, "example-org") == {0: slot(5)}
    for owner in (None, ""):
        with pytest.raises(vm.SettingsError, match="set ENGSYS_VM_ORGANIZATION to the"):
            vm.load_state(path, owner)
    for bad in ("-bad", 7):
        path.write_text(json.dumps({"slots": {"0": slot(5).__dict__ | {"organization": bad}}}))
        with pytest.raises(ValueError, match="invalid slot"):
            vm.load_state(path)


def test_the_controller_reads_legacy_state_with_the_settings_owner(settings, tmp_path):
    record = {k: v for k, v in slot(5).__dict__.items() if k != "organization"}
    (tmp_path / "state.json").write_text(json.dumps({"slots": {"0": record}}))
    controller = vm.Controller(
        settings, FakeGitHub(), FakeLauncher(tmp_path / "state.json"), state=tmp_path / "state.json"
    )
    assert controller.slots == {0: slot(5)}
    # The inferred owner is saved, so a later change of the default cannot reassign it.
    assert vm.load_state(tmp_path / "state.json") == {0: slot(5)}
    values = {k: v for k, v in MULTI.items() if k != "ENGSYS_VM_ORGANIZATION"}
    values["ENGSYS_VM_REPOSITORIES"] = "example-org/app,other-org/site"
    (tmp_path / "state.json").write_text(json.dumps({"slots": {"0": record}}))
    # Refuse to start rather than discard records of running VMs.
    with pytest.raises(vm.SettingsError, match="predates several organizations"):
        vm.Controller(
            vm.parse(values),
            FakeGitHub(),
            FakeLauncher(tmp_path / "s"),
            state=tmp_path / "state.json",
        )


def test_jobs_start_oldest_first_in_their_own_organization(multi):
    controller, github, launcher, _ = multi()
    publish(controller.limits, 2, START)
    github.jobs = {
        1: ("Other-Org", START + 5),
        2: ("example-org", START + 9),
        3: ("Other-Org", START + 1),
    }
    controller.tick(START)
    assert [record.organization for record in controller.slots.values()] == [
        "Other-Org",
        "Other-Org",
    ]
    assert [call for call in github.calls if call[0] == "register"] == [
        ("register", "Other-Org"),
        ("register", "Other-Org"),
    ]


def test_a_waiting_vm_covers_only_its_own_organizations_jobs(multi):
    controller, github, _, _ = multi()
    controller.slots = {0: slot(5, organization="Other-Org")}
    controller.save()
    github.jobs = {
        1: ("Other-Org", START + 1),
        2: ("example-org", START + 3),
        3: ("Other-Org", None),
    }
    # The waiting VM covers its organization's oldest job. Jobs without a queue time come last.
    assert controller.unserved(github.queued()[0]) == ["example-org", "Other-Org"]
    controller.slots[0].assigned = True
    assert controller.unserved(github.queued()[0]) == ["Other-Org", "example-org", "Other-Org"]


def test_a_registration_failure_skips_only_that_organization(multi):
    controller, github, launcher, logs = multi()
    publish(controller.limits, 3, START)
    controller.settings = replace(controller.settings, maximum=3)
    github.fail = {"register:Other-Org"}
    github.jobs = {
        1: ("Other-Org", START),
        2: ("Other-Org", START + 1),
        3: ("example-org", START + 2),
    }
    controller.tick(START)
    assert [call for call in github.calls if call[0] == "register"] == [
        ("register", "Other-Org"),
        ("register", "example-org"),
    ]
    assert [record.organization for record in controller.slots.values()] == ["example-org"]
    assert controller.counters.starts == {"register": 1, "started": 1}


def test_a_polling_failure_is_counted_and_logged(make):
    controller, github, _, logs = make()
    github.fail = {"queued"}
    controller.tick(START)
    assert controller.counters.poll_errors == 1
    assert f"Polling failed for {ORG}: poll failed" in logs


def test_runner_calls_use_the_slots_organization(multi):
    controller, github, launcher, _ = multi()
    controller.slots = {0: slot(5, organization="Other-Org")}
    launcher.running.add(0)
    github.fail = {"remove"}
    controller.observe(START)
    controller.teardown(0, "test")
    assert github.calls == [("busy", "Other-Org"), ("remove", "Other-Org")]
    assert controller.orphans == {5: "Other-Org"}
    github.fail = set()
    github.calls = []
    controller.retry_orphans()
    assert github.calls == [("remove", "Other-Org")] and controller.orphans == {}


def test_reconcile_covers_each_organization_and_reports_the_failed_ones(multi):
    controller, github, _, logs = multi()
    controller.slots = {
        0: slot(None, 0, organization="Other-Org"),
        1: slot(None, 1),
        2: slot(None, 2, organization="gone-org"),
    }
    github.remotes = {"other-org": {9: "engsys-vm-host-a_0-aa", 8: "engsys-vm-host-a_7-zz"}}
    github.fail = {"runners:example-org"}
    with pytest.raises(vm.ApiError, match="example-org: list down"):
        controller.reconcile()
    assert controller.slots[0].runner == 9
    # A listing failure keeps the organization's pending slot; an unserved one is dropped.
    assert controller.slots[1].runner is None and 2 not in controller.slots
    assert ("remove", "Other-Org") in github.calls and github.removed == [8]
    github.fail = set()
    controller.reconcile()
    assert 1 not in controller.slots
    assert controller.counters.teardowns == {"unregistered": 2}


def test_reload_refuses_to_drop_an_organization_while_its_vms_run(loop, capsys):
    write_settings(loop.path, MULTI)

    def sleep(seconds):
        write_settings(loop.path, VALUES | {"ENGSYS_VM_POLL_SEC": "30"})
        loop.handlers[signal.SIGHUP]()

    other = slot(5, organization="Other-Org").__dict__
    (loop.tmp / "state.json").write_text(json.dumps({"slots": {"0": other}}))
    loop.launcher.running.add(0)
    loop.go(sleep, passes=2)
    assert len(loop.clients) == 1
    assert "before dropping an organization" in capsys.readouterr().err


def test_reload_adds_an_organization_while_vms_run(loop):
    def sleep(seconds):
        write_settings(loop.path, MULTI)
        loop.handlers[signal.SIGHUP]()

    (loop.tmp / "state.json").write_text(json.dumps({"slots": {"0": slot(5).__dict__}}))
    loop.launcher.running.add(0)
    loop.go(sleep, passes=2)
    assert loop.clients[-1].settings.organizations == ("example-org", "Other-Org")


def test_fleet_reports_a_malformed_reply_as_that_organizations_api_error():
    class Broken(Client):
        def queued(self):
            raise KeyError("status")

        def register(self, name):
            raise TypeError("bad runner")

    fleet = vm.Fleet(
        vm.parse(MULTI),
        lambda settings, owner: (Broken if owner == "Other-Org" else Client)(settings, owner),
    )
    assert fleet.queued() == (
        {11: ("example-org", START)},
        ["Other-Org: GitHub sent an unexpected reply in Other-Org: 'status'"],
    )
    with pytest.raises(vm.ApiError, match="unexpected reply in other-org: bad runner") as raised:
        fleet.register("other-org", "n")
    assert raised.value.status is None


def test_a_failing_organization_waits_so_another_can_start(multi):
    times = [START]
    controller, github, launcher, _ = multi(clock=lambda: times[0])
    publish(controller.limits, 1, START)
    github.fail = {"register:Other-Org"}
    github.jobs = {1: ("Other-Org", START), 2: ("example-org", START + 5)}
    controller.tick(START)
    assert controller.paused == {"other-org": START + 60}
    assert [record.organization for record in controller.slots.values()] == ["example-org"]
    # Within the pause the older job's organization is not retried, even with a free place.
    controller.slots = {}
    github.calls = []
    times[0] = START + 59
    publish(controller.limits, 1, START + 59)
    controller.tick(START + 59)
    assert [c for c in github.calls if c[0] == "register"] == [("register", "example-org")]
    # After it, the organization is tried again, and a success ends the pause.
    controller.slots = {}
    github.calls = []
    github.fail = set()
    times[0] = START + 60
    publish(controller.limits, 1, START + 60)
    controller.tick(START + 60)
    assert [c for c in github.calls if c[0] == "register"] == [("register", "Other-Org")]
    assert controller.paused == {}


def test_orphans_are_matched_by_organization_and_runner(multi):
    controller, github, _, logs = multi()
    controller.slots = {0: slot(5, organization="Other-Org")}
    controller.orphans = {5: "example-org", 6: "other-org"}
    controller.retry_orphans()
    # Runner 5 is live only in Other-Org, so example-org's orphan 5 is retried.
    assert github.calls == [("remove", "example-org"), ("remove", "other-org")]
    controller.slots = {}
    github.calls = []
    controller.orphans = {9: "example-org"}
    github.remotes = {"other-org": {9: "engsys-vm-host-a_3-zz"}}
    github.fail = {"runners:example-org"}
    with pytest.raises(vm.ApiError):
        controller.reconcile()
    # An orphan of one organization does not hide a stray with the same ID in another.
    assert ("remove", "Other-Org") in github.calls


def test_orphans_of_an_unserved_organization_are_reported_at_start(settings, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"slots": {}, "orphans": {"7": "gone-org", "8": ORG}}))
    logs = []
    vm.Controller(settings, FakeGitHub(), FakeLauncher(state), state=state, log=logs.append)
    assert logs == [
        "Runner 7 of gone-org remains registered, and the pool no longer serves gone-org: "
        "remove it in GitHub."
    ]


def test_reload_refuses_to_drop_an_organization_with_runners_to_remove(loop, capsys, monkeypatch):
    write_settings(loop.path, MULTI)

    def refuse(self, organization, runner):
        raise vm.ApiError("busy runner")

    monkeypatch.setattr(FakeGitHub, "remove", refuse)

    def sleep(seconds):
        write_settings(loop.path, VALUES)
        loop.handlers[signal.SIGHUP]()

    (loop.tmp / "state.json").write_text(json.dumps({"slots": {}, "orphans": {"7": "Other-Org"}}))
    loop.go(sleep, passes=2)
    assert len(loop.clients) == 1
    assert "wait until its runners are removed" in capsys.readouterr().err
