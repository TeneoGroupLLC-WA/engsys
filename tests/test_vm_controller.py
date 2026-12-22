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

import pytest

from install import vm_controller as vm

DIGEST = "ab" * 32
VALUES = {
    "ENGSYS_VM_ORGANIZATION": "example-org",
    "ENGSYS_VM_REPOSITORIES": "example-org/app, tool,App",
    "ENGSYS_VM_LABEL": "engsys-vm",
    "ENGSYS_VM_RUNNER_GROUP": "engsys vm pool",
    "ENGSYS_VM_IMAGE": "/srv/example-ci/vm/base.qcow2",
    "ENGSYS_VM_IMAGE_SHA256": DIGEST,
    "ENGSYS_GITHUB_APP_ID": "12345",
    "ENGSYS_GITHUB_APP_KEY_FILE": "/etc/engsys/vm/app.pem",
}
GIB = 1 << 30
MIB = 1 << 20


@pytest.fixture
def settings():
    return vm.parse(VALUES)


def test_parse_reads_required_values_and_defaults(settings):
    assert settings == vm.Settings(
        organization="example-org",
        repositories=("app", "tool"),
        label="engsys-vm",
        runner_group="engsys vm pool",
        image=Path("/srv/example-ci/vm/base.qcow2"),
        image_sha256=DIGEST,
        app_id="12345",
        app_key=Path("/etc/engsys/vm/app.pem"),
        maximum=2,
        memory_mib=8192,
        disk_gib=40,
        reserve_mib=6144,
        poll_sec=15,
        idle_sec=600,
        lifetime_sec=21600,
        free_bytes=8589934592,
        sample_sec=5,
    )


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
        ({"ENGSYS_VM_REPOSITORIES": "other/app"}, "other/app is outside"),
        ({"ENGSYS_VM_REPOSITORIES": "app,.."}, "repository names"),
        ({"ENGSYS_VM_REPOSITORIES": "app,"}, "repository names"),
        ({"ENGSYS_VM_REPOSITORIES": "a b"}, "repository names"),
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
        ("ENGSYS_VM_DISK_GIB", 8, 2048, "disk_gib", 1),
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
    github = vm.GitHub(settings, opener=opener, sign=sign, clock=lambda: clock[0])
    return github, opener, signed, clock


def test_jwt_is_signed_by_the_app_key(settings):
    github, _, signed, _ = client(settings, {})
    header, body, signature = github.jwt().split(".")
    assert decode(header) == {"alg": "RS256", "typ": "JWT"}
    assert decode(body) == {"iat": int(START) - 60, "exp": int(START) + 540, "iss": "12345"}
    assert signature == base64.urlsafe_b64encode(b"sig").rstrip(b"=").decode()
    assert signed == [(settings.app_key, f"{header}.{body}".encode())]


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


def test_queued_lists_labelled_queued_jobs_oldest_first(settings):
    base = "https://api.github.com/repos/example-org"
    job = {"status": "queued", "labels": ["engsys-vm"], "created_at": "2026-12-22T00:00:05Z"}
    replies = {
        ("GET", f"{base}/app/actions/runs?status=queued&per_page=100"): {
            "workflow_runs": [{"id": 1}]
        },
        ("GET", f"{base}/app/actions/runs?status=in_progress&per_page=100"): {
            "workflow_runs": [{"id": 2}]
        },
        ("GET", f"{base}/tool/actions/runs?status=queued&per_page=100"): {"workflow_runs": []},
        ("GET", f"{base}/tool/actions/runs?status=in_progress&per_page=100"): {"workflow_runs": []},
        ("GET", f"{base}/app/actions/runs/1/jobs?filter=latest&per_page=100"): {
            "jobs": [
                job,
                job | {"labels": ["ubuntu-latest"]},
                job | {"status": "in_progress"},
            ]
        },
        ("GET", f"{base}/app/actions/runs/2/jobs?filter=latest&per_page=100"): {
            "jobs": [job | {"created_at": "2026-12-22T00:00:01Z"}]
        },
    }
    github, _, _, _ = client(settings, replies)
    assert github.queued() == [START + 1, START + 5]


def test_register_creates_a_single_use_runner_in_the_group(settings):
    base = "https://api.github.com/orgs/example-org/actions"
    replies = {
        ("GET", f"{base}/runner-groups?per_page=100"): {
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
    url = "https://api.github.com/orgs/example-org/actions/runner-groups?per_page=100"
    github, _, _, _ = client(settings, {("GET", url): {"runner_groups": []}})
    with pytest.raises(vm.ApiError, match="Runner group engsys vm pool does not exist"):
        github.register("engsys-vm-0-aa")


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
    url = "https://api.github.com/orgs/example-org/actions/runners?per_page=100"
    runners = [{"id": 1, "name": "engsys-vm-0-aa"}, {"id": 2, "name": "engsys-ci"}]
    github, _, _, _ = client(settings, {("GET", url): {"runners": runners}})
    assert github.runners() == {1: "engsys-vm-0-aa"}


class FakeGitHub:
    def __init__(self):
        self.jobs = []
        self.status = {}
        self.registered = []
        self.removed = []
        self.stray = {}
        self.fail = None
        self.next_id = 100

    def queued(self):
        return list(self.jobs)

    def register(self, name):
        if self.fail == "register":
            raise vm.ApiError("no")
        self.next_id += 1
        self.registered.append(name)
        return self.next_id, f"config-{name}"

    def busy(self, runner):
        if self.fail == "busy":
            raise vm.ApiError("status down")
        return self.status.get(runner, False)

    def runners(self):
        return dict(self.stray)

    def remove(self, runner):
        if self.fail == "remove":
            raise vm.ApiError("remove down")
        self.removed.append(runner)


class FakeLauncher:
    def __init__(self, state):
        self.state = state
        self.running = set()
        self.started = []
        self.stopped = []
        self.resident = {}
        self.disk = {}
        self.fail = None

    def start(self, slot, name, config):
        if self.fail == "start":
            raise OSError("boot failed")
        saved = json.loads(self.state.read_text())["slots"]
        assert saved[str(slot)]["name"] == name
        self.started.append((slot, name, config))
        self.running.add(slot)

    def active(self, slot):
        return slot in self.running

    def stop(self, slot):
        if self.fail == "stop":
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
            "memory": lambda: 64 * GIB,
            "free_disk": lambda path: 1000 * GIB,
            "image_check": lambda path, digest: True,
            "log": logs.append,
        } | changes
        controller = vm.Controller(replace(settings, **{}), github, launcher, **options)
        controller.passes = 1
        return controller, github, launcher, logs

    return build


def test_start_registers_records_the_slot_and_boots(make, monkeypatch):
    controller, github, launcher, logs = make()
    monkeypatch.setattr(vm.secrets, "token_hex", lambda size: "a1b2c3d4")
    assert controller.start(START) is True
    assert github.registered == ["engsys-vm-0-a1b2c3d4"]
    assert launcher.started == [(0, "engsys-vm-0-a1b2c3d4", "config-engsys-vm-0-a1b2c3d4")]
    assert controller.slots == {0: vm.Slot(runner=101, name="engsys-vm-0-a1b2c3d4", started=START)}
    assert vm.load_state(controller.state) == controller.slots
    assert controller.counters.starts == {"started": 1}
    assert logs == ["Slot 0 started engsys-vm-0-a1b2c3d4."]
    assert controller.start(START) is True
    assert sorted(controller.slots) == [0, 1]


def test_start_refuses_an_image_that_does_not_match(make):
    checked = []
    controller, github, launcher, logs = make(
        image_check=lambda path, digest: checked.append((path, digest)) and False
    )
    assert controller.start(START) is False
    assert checked == [(controller.settings.image, DIGEST)]
    assert github.registered == [] and launcher.started == []
    assert controller.counters.starts == {"image": 1}
    assert logs == ["The VM base image does not match ENGSYS_VM_IMAGE_SHA256."]


def test_start_reports_registration_failure(make):
    controller, github, launcher, logs = make()
    github.fail = "register"
    assert controller.start(START) is False
    assert controller.slots == {} and launcher.started == []
    assert controller.counters.starts == {"register": 1}
    assert logs == ["Runner registration failed: no"]


def test_start_tears_down_a_vm_that_fails_to_boot(make):
    controller, github, launcher, logs = make()
    launcher.fail = "start"
    assert controller.start(START) is False
    assert controller.slots == {}
    assert github.removed == [101] and launcher.stopped == [0]
    assert controller.counters.starts == {"boot": 1}
    assert controller.counters.teardowns == {"boot": 1}
    assert logs == ["Slot 0 failed to boot: boot failed", "Slot 0 torn down: boot."]
    assert vm.load_state(controller.state) == {}


def test_admission_fails_closed_without_a_fresh_limit(make, tmp_path):
    controller, *_ = make()
    assert controller.admit(START) is None
    assert controller.admit(START + 15) is None
    assert controller.admit(START + 15.5) == "signal"
    assert controller.admit(START - 1) == "signal"
    for text in ("", "{}", '{"generated": 1, "limits": {}}', '{"generated": "x", "limits": 1}'):
        controller.limits.write_text(text)
        assert controller.admit(START) == "signal"
    for limit in (-1, 1.5, "1", None):
        publish(controller.limits, limit, START)
        assert controller.admit(START) == "signal"
    controller.limits.unlink()
    assert controller.admit(START) == "signal"


def test_admission_applies_the_governor_limit_and_the_maximum(make):
    controller, *_ = make()
    controller.slots[0] = vm.Slot(1, "engsys-vm-0-a", START)
    publish(controller.limits, 1, START)
    assert controller.admit(START) == "limit"
    publish(controller.limits, 0, START)
    assert controller.admit(START) == "limit"
    publish(controller.limits, 5, START)
    assert controller.admit(START) is None
    controller.slots[1] = vm.Slot(2, "engsys-vm-1-a", START)
    assert controller.admit(START) == "limit"


def test_admission_counts_running_vms_unused_memory(make):
    need = (8192 + 6144) * MIB + (8192 * MIB - 3 * GIB)
    available = [need]
    controller, _, launcher, _ = make(memory=lambda: available[0])
    controller.slots[0] = vm.Slot(1, "engsys-vm-0-a", START)
    launcher.resident[0] = 3 * GIB
    assert controller.admit(START) is None
    available[0] -= 1
    assert controller.admit(START) == "memory"
    launcher.resident[0] = 9 * GIB
    available[0] = (8192 + 6144) * MIB
    assert controller.admit(START) is None


def test_admission_counts_running_vms_disk_growth(make, settings):
    need = 40 * GIB + (40 * GIB - 5 * GIB) + settings.free_bytes
    free = [need]
    seen = []
    controller, _, launcher, _ = make(free_disk=lambda path: seen.append(path) or free[0])
    controller.slots[0] = vm.Slot(1, "engsys-vm-0-a", START)
    launcher.disk[0] = 5 * GIB
    assert controller.admit(START) is None
    assert seen == [settings.image.parent]
    free[0] -= 1
    assert controller.admit(START) == "disk"
    launcher.disk[0] = 50 * GIB
    free[0] = 40 * GIB + settings.free_bytes
    assert controller.admit(START) is None


def running(controller, launcher, index, runner, started=START):
    controller.slots[index] = vm.Slot(runner, f"engsys-vm-{index}-a", started)
    launcher.running.add(index)


def test_observe_marks_assignment_and_tears_down_exited_vms(make):
    controller, github, launcher, logs = make()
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


def test_observe_enforces_idle_time_only_before_a_job(make, settings):
    controller, github, launcher, _ = make()
    running(controller, launcher, 0, 5)
    running(controller, launcher, 1, 6)
    github.status = {6: True}
    controller.observe(START + settings.idle_sec - 1)
    assert sorted(controller.slots) == [0, 1]
    github.status = {}
    controller.observe(START + settings.idle_sec)
    assert list(controller.slots) == [1]
    assert controller.counters.teardowns == {"idle": 1}


def test_observe_enforces_the_lifetime_cap_even_without_github(make, settings):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    controller.slots[0].assigned = True
    github.fail = "busy"
    controller.observe(START + settings.lifetime_sec - 1)
    assert list(controller.slots) == [0]
    assert logs[-1] == "Runner status for slot 0 is unavailable: status down"
    github.fail = None
    controller.observe(START + settings.lifetime_sec)
    assert controller.slots == {}
    assert controller.counters.teardowns == {"lifetime": 1}


def test_observe_stops_a_vm_after_its_registration_is_removed(make):
    controller, github, launcher, _ = make()
    running(controller, launcher, 0, 5)
    controller.slots[0].assigned = True
    github.status = {5: None}
    controller.observe(START + 10)
    assert controller.slots[0].removed_at == START + 10
    controller.observe(START + 10 + vm.FINISH_GRACE_SEC - 1)
    assert controller.slots[0].removed_at == START + 10
    controller.observe(START + 10 + vm.FINISH_GRACE_SEC)
    assert controller.slots == {}
    assert controller.counters.teardowns == {"finished": 1}


@pytest.mark.parametrize("failure", ["stop", "remove"])
def test_teardown_keeps_the_slot_to_retry(make, failure):
    controller, github, launcher, logs = make()
    running(controller, launcher, 0, 5)
    controller.save()
    (launcher if failure == "stop" else github).fail = failure
    controller.teardown(0, "idle")
    assert list(controller.slots) == [0]
    assert logs[-1].startswith("Teardown of slot 0 (idle) will be retried: ")
    assert controller.counters.teardowns == {}
    assert list(vm.load_state(controller.state)) == [0]


def test_tick_starts_one_vm_per_unserved_job(make):
    controller, github, launcher, _ = make()
    github.jobs = [START + 3, START + 5]
    controller.tick(START + 10)
    assert sorted(controller.slots) == [0, 1]
    assert controller.demand == 2 and controller.oldest == START + 3
    controller.tick(START + 20)
    assert controller.demand == 0 and len(github.registered) == 2
    github.status = {101: True}
    controller.tick(START + 30)
    assert controller.demand == 1
    assert controller.counters.deferrals == {"limit": 1}
    github.jobs = []
    controller.tick(START + 40)
    assert controller.demand == 0 and controller.oldest is None


def test_tick_defers_with_the_admission_reason(make):
    controller, github, _, _ = make(memory=lambda: 0)
    github.jobs = [START]
    controller.tick(START + 1)
    assert controller.slots == {}
    assert controller.counters.deferrals == {"memory": 1}


def test_tick_stops_starting_after_a_failed_start(make):
    controller, github, _, _ = make()
    github.jobs = [START, START]
    github.fail = "register"
    controller.tick(START + 1)
    assert controller.counters.starts == {"register": 1}


def test_tick_reconciles_on_the_first_pass_and_periodically(make):
    controller, github, launcher, logs = make()
    controller.passes = 0
    running(controller, launcher, 3, 5)
    github.stray = {5: "engsys-vm-3-a", 9: "engsys-vm-1-old"}
    controller.tick(START)
    assert github.removed == [9]
    assert logs[0] == "Removed stray runner registration engsys-vm-1-old."
    assert launcher.stopped == [i for i in range(16) if i != 3]
    for _ in range(vm.RECONCILE_EVERY - 1):
        controller.tick(START)
    assert github.removed == [9]
    controller.tick(START)
    assert github.removed == [9, 9]


def test_unusable_state_starts_empty_so_reconciliation_cleans_up(make, tmp_path):
    (tmp_path / "state.json").write_text('{"slots": {"0": {"runner": "x", "name": "y"}}}')
    controller, _, _, logs = make()
    assert controller.slots == {}
    assert logs[0].startswith("Ignored an unusable VM state file:")


def test_load_state_reads_saved_slots(tmp_path):
    path = tmp_path / "state.json"
    assert vm.load_state(path) == {}
    slot = vm.Slot(5, "engsys-vm-2-a", START, assigned=True, removed_at=START + 1)
    vm.write_atomic(path, json.dumps({"slots": {"2": slot.__dict__}}))
    assert vm.load_state(path) == {2: slot}
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    for record in ({"runner": "5", "name": "engsys-vm-2-a"}, {"runner": 5, "name": "other"}):
        path.write_text(json.dumps({"slots": {"2": record | {"started": START}}}))
        with pytest.raises(ValueError, match="invalid slot"):
            vm.load_state(path)


def test_available_bytes_reads_memavailable(tmp_path):
    (tmp_path / "meminfo").write_text("MemTotal: 10 kB\nMemAvailable:   2048 kB\n")
    assert vm.available_bytes(tmp_path) == 2048 * 1024
    (tmp_path / "meminfo").write_text("MemTotal: 10 kB\n")
    with pytest.raises(ValueError, match="MemAvailable is missing"):
        vm.available_bytes(tmp_path)


def test_image_matches_checks_the_whole_file(tmp_path):
    image = tmp_path / "base.qcow2"
    data = os.urandom((1 << 20) + 7)
    image.write_bytes(data)
    assert vm.image_matches(image, hashlib.sha256(data).hexdigest())
    assert not vm.image_matches(image, hashlib.sha256(data[:-1]).hexdigest())
    assert not vm.image_matches(tmp_path / "missing", hashlib.sha256(b"").hexdigest())


def test_metrics_report_demand_outcomes_and_image_age(make, tmp_path, settings):
    image = tmp_path / "base.qcow2"
    image.write_bytes(b"x")
    os.utime(image, (START - 100, START - 100))
    controller, *_ = make()
    controller.settings = replace(settings, image=image)
    controller.slots[0] = vm.Slot(1, "engsys-vm-0-a", START)
    controller.demand, controller.oldest = 3, START + 0.25
    controller.counters.starts = {"started": 2, "boot": 1}
    controller.counters.deferrals = {"memory": 4}
    controller.counters.teardowns = {"idle": 1}
    controller.counters.poll_errors = 2
    text = controller.metrics(START + 0.5)
    samples = [line for line in text.splitlines() if not line.startswith("#")]
    assert samples == [
        "engsys_vm_generated_timestamp_seconds 1797897600.5",
        "engsys_vm_running 1",
        "engsys_vm_demand 3",
        "engsys_vm_oldest_demand_timestamp_seconds 1797897600.25",
        'engsys_vm_starts_total{outcome="boot"} 1',
        'engsys_vm_starts_total{outcome="started"} 2',
        'engsys_vm_deferrals_total{reason="memory"} 4',
        'engsys_vm_teardowns_total{reason="idle"} 1',
        "engsys_vm_poll_errors_total 2",
        "engsys_vm_image_age_seconds 100.5",
    ]
    assert "# TYPE engsys_vm_starts_total counter" in text
    assert "# TYPE engsys_vm_demand gauge" in text
    assert "# HELP engsys_vm_running VMs the controller is tracking." in text
    controller.oldest = None
    image.unlink()
    names = [line.split()[0] for line in controller.metrics(START).splitlines() if line[0] != "#"]
    assert "engsys_vm_oldest_demand_timestamp_seconds" not in names
    assert "engsys_vm_image_age_seconds" not in names
    assert "engsys_vm_running" in names


def write_settings(path, values=VALUES):
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))


def test_run_polls_publishes_metrics_and_reloads(tmp_path, monkeypatch):
    path = tmp_path / "settings.env"
    write_settings(path)
    output = tmp_path / "engsys-vm.prom"
    handlers = {}
    monkeypatch.setattr(
        vm.signal, "signal", lambda number, handler: handlers.update({number: handler})
    )
    monkeypatch.setattr(vm, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(vm, "LIMITS", tmp_path / "limits.json")
    clients = []
    sleeps = []

    class Client(FakeGitHub):
        def __init__(self, settings):
            super().__init__()
            self.settings = settings
            clients.append(self)

        def queued(self):
            if len(sleeps) == 1:
                raise vm.ApiError("poll failed")
            return []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            write_settings(path, VALUES | {"ENGSYS_VM_POLL_SEC": "30"})
            handlers[signal.SIGHUP]()
        if len(sleeps) == 2:
            path.write_text("bad\n")
            handlers[signal.SIGHUP]()

    launcher = FakeLauncher(tmp_path / "state.json")
    vm.run(path, output, launcher, clock=lambda: START, sleep=sleep, passes=3, client=Client)
    assert sleeps == [15, 30, 30]
    assert [c.settings.poll_sec for c in clients] == [15, 30]
    text = output.read_text()
    assert "engsys_vm_poll_errors_total 1" in text
    assert oct(output.stat().st_mode & 0o777) == "0o644"


def test_run_keeps_the_client_when_reloaded_settings_are_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "settings.env"
    write_settings(path)
    handlers = {}
    monkeypatch.setattr(
        vm.signal, "signal", lambda number, handler: handlers.update({number: handler})
    )
    monkeypatch.setattr(vm, "STATE", tmp_path / "state.json")
    clients = []

    def make_client(settings):
        clients.append(settings)
        return FakeGitHub()

    def sleep(seconds):
        handlers[signal.SIGHUP]()

    launcher = FakeLauncher(tmp_path / "state.json")
    vm.run(
        path,
        tmp_path / "out.prom",
        launcher,
        clock=lambda: START,
        sleep=sleep,
        passes=2,
        client=make_client,
    )
    assert len(clients) == 1


def test_main_needs_a_launcher_and_reports_bad_settings(tmp_path, monkeypatch, capsys):
    assert vm.main([str(tmp_path / "out.prom")]) == 2
    assert "launcher is not installed" in capsys.readouterr().err
    path = tmp_path / "settings.env"
    write_settings(path, VALUES | {"ENGSYS_VM_MAX": "0"})
    monkeypatch.setattr(vm.signal, "signal", lambda *args: None)
    launcher = FakeLauncher(tmp_path / "state.json")
    assert vm.main(["--settings", str(path), str(tmp_path / "out.prom")], launcher) == 1
    assert "VM controller stopped: Set ENGSYS_VM_MAX" in capsys.readouterr().err
    calls = []
    monkeypatch.setattr(vm, "run", lambda *args: calls.append(args))
    assert vm.main(["--settings", str(path), str(tmp_path / "out.prom")], launcher) == 0
    assert calls == [(path, tmp_path / "out.prom", launcher)]
