import io
import json
import os
import subprocess
import urllib.error
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from install import monitor

NOW = 1_800_000_000.0
KEY = "/etc/engsys/monitor/app.pem"
TOKEN = "ghs_" + "t" * 36
BASE = {
    "ENGSYS_MONITOR_APP_ID": "12345",
    "ENGSYS_MONITOR_APP_KEY_FILE": KEY,
    "ENGSYS_MONITOR_REPOSITORIES": "example-org/alpha, example-org/beta",
    "ENGSYS_MONITOR_RESTART": "example-org/alpha:ci.yml,example-org/alpha:data-checks.yml",
    "ENGSYS_MONITOR_SCHEDULED": "example-org/alpha:ci.yml",
    "ENGSYS_MONITOR_VM_METRICS": "http://vm.example.org:9100/metrics",
    "ENGSYS_MONITOR_VM_LABEL": "engsys-vm",
    "ENGSYS_MONITOR_VM_CANARY": "example-org/alpha:canary.yml",
    "ENGSYS_MONITOR_HOST_METRICS": "https://host.example.org/metrics",
    "ENGSYS_MONITOR_HOST_LABEL": "engsys-host",
    "ENGSYS_MONITOR_HOST_CANARY": "example-org/alpha:canary.yml",
    "ENGSYS_MONITOR_ACT": "true",
}
SETTINGS = monitor.parse(BASE)
VM, HOST = SETTINGS.pools


def iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).isoformat().replace("+00:00", "Z")


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class Api:
    """A fake GitHub: answers by method and path, and records every request."""

    def __init__(self, owners=("example-org",)):
        self.routes = {}
        self.calls = []
        self.headers = []
        for number, owner in enumerate(owners, 1):
            self.add("GET", f"/orgs/{owner}/installation", {"id": number})
            self.add(
                "POST",
                f"/app/installations/{number}/access_tokens",
                {"token": TOKEN, "expires_at": iso(NOW + 3600)},
            )

    def add(self, method, path, answer):
        self.routes[(method, path)] = answer

    def __call__(self, request, timeout):
        path = request.full_url.removeprefix(monitor.API)
        body = json.loads(request.data) if request.data else None
        assert request.method in ("GET", "POST", "PATCH", "DELETE")
        assert timeout == 20
        self.calls.append((request.method, path, body))
        self.headers.append(request.get_header("Authorization"))
        default = 404 if request.method == "GET" else None
        answer = self.routes.get((request.method, path), default)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "error", {}, None)
        if isinstance(answer, BaseException):
            raise answer
        return Response(b"" if answer is None else json.dumps(answer).encode())

    def actions(self):
        """The calls other than token requests."""
        return [
            (method, path, body)
            for method, path, body in self.calls
            if not path.endswith("/installation") and "/access_tokens" not in path
        ]


def client(api, settings=SETTINGS):
    return monitor.GitHub(settings, opener=api, sign=lambda key, data: b"sig", clock=lambda: NOW)


def settings(**changes):
    values = {**BASE, **changes}
    return monitor.parse({key: value for key, value in values.items() if value is not None})


# Settings


def test_parse_reads_every_setting_with_defaults():
    parsed = SETTINGS
    assert parsed.app_id == "12345"
    assert parsed.app_key == Path(KEY)
    assert parsed.repositories == ("example-org/alpha", "example-org/beta")
    assert parsed.restart == (
        ("example-org/alpha", "ci.yml"),
        ("example-org/alpha", "data-checks.yml"),
    )
    assert parsed.scheduled == (("example-org/alpha", "ci.yml"),)
    assert VM == monitor.Pool(
        "vm",
        "engsys-vm",
        ("http://vm.example.org:9100/metrics",),
        ("example-org/alpha", "canary.yml"),
    )
    assert HOST.name == "host"
    assert HOST.label == "engsys-host"
    assert parsed.act is True
    assert (
        parsed.poll_sec,
        parsed.fallback_after_sec,
        parsed.stale_sec,
        parsed.queue_sec,
        parsed.recover_sec,
        parsed.canary_interval_sec,
        parsed.schedule_max_age_sec,
    ) == (60, 300, 120, 600, 900, 900, 1209600)


def test_parse_accepts_all_repositories_one_pool_and_overrides():
    parsed = settings(
        ENGSYS_MONITOR_REPOSITORIES="all",
        ENGSYS_MONITOR_RESTART=None,
        ENGSYS_MONITOR_SCHEDULED=None,
        ENGSYS_MONITOR_HOST_METRICS=None,
        ENGSYS_MONITOR_ACT=None,
        ENGSYS_MONITOR_VM_METRICS="http://a.example.org/m , http://b.example.org/m",
        ENGSYS_MONITOR_POLL_SEC="10",
        ENGSYS_MONITOR_FALLBACK_AFTER_SEC="0",
        ENGSYS_MONITOR_STALE_SEC="86400",
        ENGSYS_MONITOR_QUEUE_SEC="60",
        ENGSYS_MONITOR_RECOVER_SEC="0",
        ENGSYS_MONITOR_CANARY_INTERVAL_SEC="60",
        ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC="7776000",
    )
    assert parsed.repositories is None
    assert parsed.restart == parsed.scheduled == ()
    assert [pool.name for pool in parsed.pools] == ["vm"]
    assert parsed.pools[0].endpoints == ("http://a.example.org/m", "http://b.example.org/m")
    assert parsed.act is False
    assert (parsed.poll_sec, parsed.fallback_after_sec, parsed.stale_sec) == (10, 0, 86400)
    assert (parsed.queue_sec, parsed.recover_sec, parsed.canary_interval_sec) == (60, 0, 60)
    assert parsed.schedule_max_age_sec == 7776000


def test_parse_ignores_other_engsys_settings():
    assert settings(ENGSYS_RUNNER_USER="ci-runner") == SETTINGS


REPOSITORY_LIST = "Name each repository in ENGSYS_MONITOR_REPOSITORIES as owner/name."
KEY_MESSAGE = "Set ENGSYS_MONITOR_APP_KEY_FILE to an absolute path under /etc."


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"ENGSYS_MONITOR_TYPO": "1"}, "Unknown monitor setting ENGSYS_MONITOR_TYPO."),
        (
            {"ENGSYS_MONITOR_TYPO": "1", "ENGSYS_MONITOR_A": "1"},
            "Unknown monitor setting ENGSYS_MONITOR_A.",
        ),
        ({"ENGSYS_MONITOR_APP_ID": None}, "Set ENGSYS_MONITOR_APP_ID to the monitor App's ID."),
        ({"ENGSYS_MONITOR_APP_ID": "0"}, "Set ENGSYS_MONITOR_APP_ID to the monitor App's ID."),
        ({"ENGSYS_MONITOR_APP_KEY_FILE": None}, KEY_MESSAGE),
        ({"ENGSYS_MONITOR_APP_KEY_FILE": "/srv/app.pem"}, KEY_MESSAGE),
        ({"ENGSYS_MONITOR_APP_KEY_FILE": "/etc/../app.pem"}, KEY_MESSAGE),
        ({"ENGSYS_MONITOR_APP_KEY_FILE": "/etcx/app.pem"}, KEY_MESSAGE),
        (
            {"ENGSYS_MONITOR_REPOSITORIES": None},
            "Set ENGSYS_MONITOR_REPOSITORIES to all or to owner/name entries.",
        ),
        (
            {"ENGSYS_MONITOR_REPOSITORIES": " , "},
            "Set ENGSYS_MONITOR_REPOSITORIES to all or to owner/name entries.",
        ),
        ({"ENGSYS_MONITOR_REPOSITORIES": "alpha"}, REPOSITORY_LIST),
        ({"ENGSYS_MONITOR_REPOSITORIES": "all,example-org/alpha"}, REPOSITORY_LIST),
        ({"ENGSYS_MONITOR_REPOSITORIES": "example-org/.."}, REPOSITORY_LIST),
        ({"ENGSYS_MONITOR_REPOSITORIES": "example-org/."}, REPOSITORY_LIST),
        ({"ENGSYS_MONITOR_REPOSITORIES": "-bad/alpha"}, REPOSITORY_LIST),
        (
            {"ENGSYS_MONITOR_RESTART": "example-org/alpha"},
            "Write each entry of ENGSYS_MONITOR_RESTART as owner/name:workflow.yml.",
        ),
        (
            {"ENGSYS_MONITOR_RESTART": "example-org/alpha:ci.sh"},
            "Write each entry of ENGSYS_MONITOR_RESTART as owner/name:workflow.yml.",
        ),
        (
            {"ENGSYS_MONITOR_SCHEDULED": "alpha:ci.yml"},
            "Name each repository in ENGSYS_MONITOR_SCHEDULED as owner/name.",
        ),
        (
            {"ENGSYS_MONITOR_VM_METRICS": "ftp://vm.example.org/m"},
            "Set ENGSYS_MONITOR_VM_METRICS to http or https metrics URLs.",
        ),
        (
            {"ENGSYS_MONITOR_VM_METRICS": "http://vm.example.org/m,ftp://x.example.org"},
            "Set ENGSYS_MONITOR_VM_METRICS to http or https metrics URLs.",
        ),
        (
            {"ENGSYS_MONITOR_VM_LABEL": None},
            "Set ENGSYS_MONITOR_VM_LABEL to the pool's runner label.",
        ),
        (
            {"ENGSYS_MONITOR_HOST_LABEL": "vm"},
            "Set ENGSYS_MONITOR_HOST_LABEL to the pool's runner label.",
        ),
        (
            {"ENGSYS_MONITOR_VM_CANARY": None},
            "Set ENGSYS_MONITOR_VM_CANARY to one owner/name:workflow.yml.",
        ),
        (
            {"ENGSYS_MONITOR_VM_CANARY": "example-org/a:c.sh"},
            "Write each entry of ENGSYS_MONITOR_VM_CANARY as owner/name:workflow.yml.",
        ),
        (
            {"ENGSYS_MONITOR_VM_CANARY": "example-org/a:c.yml,example-org/b:c.yml"},
            "Set ENGSYS_MONITOR_VM_CANARY to one owner/name:workflow.yml.",
        ),
        (
            {"ENGSYS_MONITOR_VM_METRICS": None, "ENGSYS_MONITOR_HOST_METRICS": ""},
            "Set the metrics endpoints of at least one pool.",
        ),
        ({"ENGSYS_MONITOR_ACT": "yes"}, "Set ENGSYS_MONITOR_ACT to true or false."),
        ({"ENGSYS_MONITOR_POLL_SEC": "9"}, "Set ENGSYS_MONITOR_POLL_SEC from 10 to 3600."),
        ({"ENGSYS_MONITOR_POLL_SEC": "3601"}, "Set ENGSYS_MONITOR_POLL_SEC from 10 to 3600."),
        ({"ENGSYS_MONITOR_POLL_SEC": "060"}, "Set ENGSYS_MONITOR_POLL_SEC from 10 to 3600."),
        ({"ENGSYS_MONITOR_POLL_SEC": "1234567890"}, "Set ENGSYS_MONITOR_POLL_SEC from 10 to 3600."),
        ({"ENGSYS_MONITOR_QUEUE_SEC": "-1"}, "Set ENGSYS_MONITOR_QUEUE_SEC from 60 to 86400."),
        ({"ENGSYS_MONITOR_STALE_SEC": "9"}, "Set ENGSYS_MONITOR_STALE_SEC from 10 to 86400."),
        (
            {"ENGSYS_MONITOR_FALLBACK_AFTER_SEC": "86401"},
            "Set ENGSYS_MONITOR_FALLBACK_AFTER_SEC from 0 to 86400.",
        ),
        (
            {"ENGSYS_MONITOR_RECOVER_SEC": "86401"},
            "Set ENGSYS_MONITOR_RECOVER_SEC from 0 to 86400.",
        ),
        (
            {"ENGSYS_MONITOR_CANARY_INTERVAL_SEC": "59"},
            "Set ENGSYS_MONITOR_CANARY_INTERVAL_SEC from 60 to 86400.",
        ),
        (
            {"ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC": "86399"},
            "Set ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC from 86400 to 7776000.",
        ),
        (
            {"ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC": "7776001"},
            "Set ENGSYS_MONITOR_SCHEDULE_MAX_AGE_SEC from 86400 to 7776000.",
        ),
    ],
)
def test_parse_rejects_invalid_settings(change, message):
    with pytest.raises(monitor.SettingsError) as raised:
        settings(**change)
    assert str(raised.value) == message


def test_parse_reads_a_host_pool_after_an_unset_vm_pool():
    parsed = settings(ENGSYS_MONITOR_VM_METRICS=None)
    assert [pool.name for pool in parsed.pools] == ["host"]
    assert parsed.pools[0].endpoints == ("https://host.example.org/metrics",)
    assert parsed.pools[0].canary == ("example-org/alpha", "canary.yml")


def test_restartable_compares_repositories_without_case():
    assert SETTINGS.restartable("Example-Org/ALPHA") == {"ci.yml", "data-checks.yml"}
    assert SETTINGS.restartable("example-org/beta") == set()


def test_read_env_reads_assignments_and_rejects_invalid_lines(tmp_path):
    path = tmp_path / "settings.env"
    path.write_text("# comment\n\n  ENGSYS_MONITOR_ACT=true  \nENGSYS_Y=a=b\n")
    assert monitor.read_env(path) == {"ENGSYS_MONITOR_ACT": "true", "ENGSYS_Y": "a=b"}
    for text in ("OTHER=1\n", "ENGSYS_A\n", "ENGSYS_A=1\nENGSYS_A=2\n", "engsys_a=1\n"):
        path.write_text(text)
        with pytest.raises(monitor.SettingsError) as raised:
            monitor.read_env(path)
        assert str(raised.value) == "The monitor settings file has an invalid line."


def test_read_env_accepts_spaces_around_key_only_when_stripped(tmp_path):
    path = tmp_path / "settings.env"
    path.write_text("ENGSYS_X =1\n")
    with pytest.raises(monitor.SettingsError):
        monitor.read_env(path)


# The key


def fake_stat(mode, uid=0):
    return SimpleNamespace(st_mode=mode, st_uid=uid)


@pytest.fixture
def stats(monkeypatch):
    table = {}

    def lstat(self):
        if str(self) not in table:
            raise FileNotFoundError(str(self))
        return table[str(self)]

    monkeypatch.setattr(monitor.Path, "lstat", lstat)
    folder = 0o040755
    table.update(
        {
            "/": fake_stat(folder),
            "/etc": fake_stat(folder),
            "/etc/engsys": fake_stat(folder),
            "/etc/engsys/monitor": fake_stat(folder),
            KEY: fake_stat(0o100600),
        }
    )
    return table


def test_check_private_accepts_a_root_only_key(stats):
    monitor.check_private(Path(KEY))
    stats[KEY] = fake_stat(0o100400)
    monitor.check_private(Path(KEY))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (KEY, fake_stat(0o100640)),
        (KEY, fake_stat(0o100601)),
        (KEY, fake_stat(0o100600, uid=1000)),
        (KEY, fake_stat(0o120777)),
        ("/etc/engsys/monitor", fake_stat(0o040775)),
        ("/etc/engsys/monitor", fake_stat(0o040757)),
        ("/etc/engsys", fake_stat(0o040755, uid=1000)),
        ("/etc", fake_stat(0o100755)),
        ("/", fake_stat(0o041777)),
    ],
)
def test_check_private_refuses_keys_others_can_reach(stats, path, value):
    stats[path] = value
    with pytest.raises(monitor.SettingsError) as raised:
        monitor.check_private(Path(KEY))
    assert str(raised.value) == (
        "The monitor App's key must be root's, mode 0600, in folders only root can change."
    )


def test_check_private_hides_the_path_of_a_missing_key(stats):
    del stats[KEY]
    with pytest.raises(monitor.SettingsError) as raised:
        monitor.check_private(Path(KEY))
    assert str(raised.value) == "The monitor App's key cannot be read."
    stats[KEY] = fake_stat(0o100600)
    del stats["/etc"]
    with pytest.raises(monitor.SettingsError, match="cannot be read"):
        monitor.check_private(Path(KEY))


# Signing and the API


def test_sign_rs256_signs_with_openssl(monkeypatch):
    seen = []

    def run(argv, **options):
        seen.append((argv, options))
        return subprocess.CompletedProcess(argv, 0, b"signed", b"")

    monkeypatch.setattr(monitor.subprocess, "run", run)
    assert monitor.sign_rs256(Path(KEY), b"data") == b"signed"
    assert seen == [
        (
            ("/usr/bin/openssl", "dgst", "-sha256", "-sign", KEY),
            {"input": b"data", "capture_output": True, "timeout": 20, "check": False},
        )
    ]


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CompletedProcess((), 1, b"signed", b""),
        subprocess.CompletedProcess((), 0, b"", b""),
        OSError("missing"),
        subprocess.TimeoutExpired("openssl", 20),
    ],
)
def test_sign_rs256_reports_failures_without_the_key_path(monkeypatch, result):
    def run(argv, **options):
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(monitor.subprocess, "run", run)
    with pytest.raises(monitor.ApiError) as raised:
        monitor.sign_rs256(Path(KEY), b"data")
    assert str(raised.value) == "The monitor App's key could not sign a token."


def test_sign_rs256_signs_with_a_real_key(tmp_path):
    if not Path(monitor.OPENSSL).exists():
        pytest.skip("openssl is not at the expected path")
    key = tmp_path / "key.pem"
    subprocess.run(
        (monitor.OPENSSL, "genrsa", "-out", str(key), "2048"), check=True, capture_output=True
    )
    assert len(monitor.sign_rs256(key, b"data")) == 256


def test_parse_time_reads_github_times():
    assert monitor.parse_time(iso(NOW)) == NOW
    assert monitor.parse_time("2027-01-15T08:00:00+00:00") == 1800000000.0
    for value in (None, 5, "yesterday"):
        with pytest.raises(monitor.ApiError) as raised:
            monitor.parse_time(value)
        assert str(raised.value) == "GitHub sent a missing or invalid time."


def test_encode_drops_padding():
    assert monitor.encode(b"a") == "YQ"
    assert monitor.encode(b"\xfb\xff") == "-_8"


def test_the_opener_refuses_redirects():
    handlers = [
        handler
        for handler in monitor.open_url.__self__.handlers
        if isinstance(handler, monitor.urllib.request.HTTPRedirectHandler)
    ]
    assert handlers
    assert all(isinstance(handler, monitor.NoRedirect) for handler in handlers)
    assert handlers[0].redirect_request(None, None, 302, "Found", {}, "https://x") is None


def test_token_asks_only_for_the_monitor_permissions_and_is_cached():
    api = Api(owners=("Example-Org",))
    signed = []

    def sign(key, data):
        signed.append((key, data))
        return b"signature"

    github = monitor.GitHub(SETTINGS, opener=api, sign=sign, clock=lambda: NOW + 0.7)
    assert github.token("Example-Org") == TOKEN
    assert github.token("example-org") == TOKEN
    key, data = signed[0]
    assert len(signed) == 1
    assert key == Path(KEY)
    header, body = data.decode().split(".")
    assert json.loads(monitor.base64.urlsafe_b64decode(header + "==")) == {
        "alg": "RS256",
        "typ": "JWT",
    }
    assert json.loads(monitor.base64.urlsafe_b64decode(body + "==")) == {
        "iat": int(NOW) - 60,
        "exp": int(NOW) + 540,
        "iss": "12345",
    }
    assert body == monitor.encode(
        json.dumps({"iat": int(NOW) - 60, "exp": int(NOW) + 540, "iss": "12345"})
        .replace(" ", "")
        .encode()
    )
    jwt = f"{data.decode()}.{monitor.encode(b'signature')}"
    assert api.headers == [f"Bearer {jwt}", f"Bearer {jwt}"]
    assert api.calls == [
        ("GET", "/orgs/Example-Org/installation", None),
        (
            "POST",
            "/app/installations/1/access_tokens",
            {
                "permissions": {
                    "actions": "write",
                    "actions_variables": "write",
                    "metadata": "read",
                    "organization_self_hosted_runners": "read",
                }
            },
        ),
    ]


def test_token_is_renewed_five_minutes_before_it_expires():
    api = Api()
    now = [NOW]
    github = monitor.GitHub(SETTINGS, opener=api, sign=lambda k, d: b"s", clock=lambda: now[0])
    github.token("example-org")
    now[0] = NOW + 3299
    github.token("example-org")
    assert len(api.calls) == 2
    now[0] = NOW + 3300
    github.token("example-org")
    assert len(api.calls) == 4


@pytest.mark.parametrize(
    ("installation", "granted", "message"),
    [
        ([], None, "no usable installation for example-org"),
        ({"id": "7"}, None, "no usable installation"),
        ({"id": True}, None, "no usable installation"),
        ({"id": 0}, {"token": TOKEN, "expires_at": iso(NOW)}, "no usable installation for"),
        ({"id": -1}, {"token": TOKEN, "expires_at": iso(NOW)}, "no usable installation for"),
        ({"id": 1}, [], "no usable installation token for example-org"),
        ({"id": 1}, {"token": "short", "expires_at": iso(NOW)}, "no usable installation token"),
        ({"id": 1}, {"token": TOKEN + " x", "expires_at": iso(NOW)}, "installation token"),
        ({"id": 1}, {"token": 5, "expires_at": iso(NOW)}, "installation token"),
        ({"id": 1}, {"token": TOKEN}, "invalid time"),
    ],
)
def test_token_rejects_unusable_answers(installation, granted, message):
    api = Api()
    api.add("GET", "/orgs/example-org/installation", installation)
    api.add("POST", "/app/installations/1/access_tokens", granted)
    with pytest.raises(monitor.ApiError, match=message):
        client(api).token("example-org")


def test_token_accepts_dotted_tokens_and_the_smallest_id():
    api = Api()
    token = "ghs_1.Z" + "a-b" * 7
    api.add("POST", "/app/installations/1/access_tokens", {"token": token, "expires_at": iso(NOW)})
    assert client(api).token("example-org") == token


def test_send_sets_headers_and_reports_failures():
    seen = []

    def opener(request, timeout):
        seen.append((request, timeout))
        return Response(b'{"ok": 1}')

    github = monitor.GitHub(SETTINGS, opener=opener)
    assert github.send("PATCH", "/x", "bearer", {"a": 1}) == {"ok": 1}
    request, timeout = seen[0]
    assert timeout == 20
    assert request.full_url == "https://api.github.com/x"
    assert request.get_method() == "PATCH"
    assert request.get_header("Authorization") == "Bearer bearer"
    assert request.get_header("Accept") == "application/vnd.github+json"
    assert request.get_header("X-github-api-version") == "2022-11-28"
    assert request.get_header("User-agent") == "engsys-monitor"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"a": 1}
    github.send("GET", "/y", "bearer")
    assert seen[1][0].data is None
    assert seen[1][0].get_header("Content-type") is None


@pytest.mark.parametrize(
    ("answer", "message", "status"),
    [
        (urllib.error.HTTPError("u", 409, "m", {}, None), "GitHub returned 409 for GET /x", 409),
        (OSError("down"), "could not be reached for GET /x: down", None),
        (monitor.http.client.IncompleteRead(b""), "could not be reached", None),
        (b"{", "invalid JSON for GET /x", None),
    ],
)
def test_send_reports_errors_with_their_status(answer, message, status):
    def opener(request, timeout):
        if isinstance(answer, BaseException):
            raise answer
        return Response(answer)

    with pytest.raises(monitor.ApiError, match=message) as raised:
        monitor.GitHub(SETTINGS, opener=opener).send("GET", "/x", "b")
    assert raised.value.status == status


def test_send_returns_none_for_an_empty_answer():
    assert (
        monitor.GitHub(SETTINGS, opener=lambda r, timeout: Response(b"")).send("DELETE", "/x", "b")
        is None
    )


def test_call_uses_the_owner_of_the_path():
    api = Api(owners=("example-org", "other-org"))
    api.add("GET", "/orgs/other-org/actions/runners", {"x": 1})
    assert client(api).call("GET", "/orgs/other-org/actions/runners") == {"x": 1}
    assert api.calls[0] == ("GET", "/orgs/other-org/installation", None)


def test_pages_reads_until_a_short_page():
    api = Api()
    path = "/repos/example-org/alpha/actions/runs"
    api.add("GET", f"{path}?status=queued&per_page=100&page=1", {"r": list(range(100))})
    api.add("GET", f"{path}?status=queued&per_page=100&page=2", {"r": [100]})
    assert client(api).pages(f"{path}?status=queued", "r") == list(range(101))
    api.add("GET", f"{path}?per_page=100&page=1", {"r": [1]})
    assert client(api).pages(path, "r") == [1]


def test_pages_reads_a_list_longer_than_ten_pages():
    api = Api()
    path = "/orgs/example-org/actions/runners"
    for page in range(1, 11):
        api.add("GET", f"{path}?per_page=100&page={page}", {"runners": [page] * 100})
    api.add("GET", f"{path}?per_page=100&page=11", {"runners": [11]})
    assert client(api).pages(path, "runners")[-1] == 11


def test_a_list_that_ends_on_the_last_allowed_page_is_complete(monkeypatch):
    monkeypatch.setattr(monitor, "PAGE", 1)
    monkeypatch.setattr(monitor, "MAX_PAGES", 2)
    api = Api()
    api.add("GET", "/orgs/example-org/x?per_page=1&page=1", {"r": [1]})
    api.add("GET", "/orgs/example-org/x?per_page=1&page=2", {"r": []})
    assert client(api).pages("/orgs/example-org/x", "r") == [1]


def test_a_list_past_the_last_allowed_page_is_an_error(monkeypatch):
    monkeypatch.setattr(monitor, "PAGE", 1)
    monkeypatch.setattr(monitor, "MAX_PAGES", 2)
    api = Api(owners=("example-org",))
    for page in (1, 2):
        api.add("GET", f"/orgs/example-org/x?per_page=1&page={page}", {"r": [page]})
        api.add(
            "GET",
            f"/app/installations?per_page=1&page={page}",
            [{"account": {"login": "example-org"}}],
        )
        api.add(
            "GET",
            f"/installation/repositories?per_page=1&page={page}",
            {"repositories": [{"full_name": "example-org/alpha"}]},
        )
    github = client(api)
    with pytest.raises(monitor.ApiError, match="longer than 2 entries"):
        github.pages("/orgs/example-org/x", "r")
    with pytest.raises(monitor.ApiError, match="/app/installations is longer"):
        github.owners()
    with pytest.raises(monitor.ApiError, match="/installation/repositories is longer"):
        github.installed("example-org")


def test_owners_and_installed_list_every_installed_repository(monkeypatch):
    api = Api(owners=("example-org", "other-org"))
    api.add(
        "GET",
        "/app/installations?per_page=100&page=1",
        [{"account": {"login": "example-org"}}, {"account": {"login": "other-org"}}],
    )
    api.add(
        "GET",
        "/installation/repositories?per_page=100&page=1",
        {
            "repositories": [
                {"full_name": "example-org/alpha", "private": False, "visibility": "public"},
                {"full_name": "example-org/secret", "private": True, "visibility": "private"},
                {"full_name": "example-org/inside", "private": True, "visibility": "internal"},
                {"full_name": "example-org/unknown"},
            ]
        },
    )
    github = client(api)
    assert github.owners() == ["example-org", "other-org"]
    jwt = github.jwt()
    assert api.headers[0] == f"Bearer {jwt}"
    assert github.installed("example-org") == [
        "example-org/alpha",
        "example-org/secret",
        "example-org/inside",
        "example-org/unknown",
    ]
    assert api.calls[0][1] == "/app/installations?per_page=100&page=1"
    assert api.calls[-1][1] == "/installation/repositories?per_page=100&page=1"
    assert api.headers[-1] == f"Bearer {TOKEN}"


def test_installed_reads_every_page(monkeypatch):
    monkeypatch.setattr(monitor, "PAGE", 1)
    monkeypatch.setattr(monitor, "MAX_PAGES", 4)
    api = Api()
    for page, name in ((1, "a"), (2, "b"), (3, "c")):
        api.add(
            "GET",
            f"/installation/repositories?per_page=1&page={page}",
            {"repositories": [{"full_name": f"example-org/{name}", "private": False}]},
        )
    api.add("GET", "/installation/repositories?per_page=1&page=4", {"repositories": []})
    names = ["example-org/a", "example-org/b", "example-org/c"]
    assert client(api).installed("example-org") == names


def test_variable_reads_the_fallback_variable_or_none():
    api = Api()
    path = "/repos/example-org/alpha/actions/variables/ENGSYS_FALLBACK"
    api.add("GET", path, {"name": "ENGSYS_FALLBACK", "value": "true"})
    assert client(api).variable("example-org/alpha") == "true"
    assert client(api).variable("example-org/beta") is None
    api.add("GET", "/repos/example-org/beta/actions/variables/ENGSYS_FALLBACK", 500)
    with pytest.raises(monitor.ApiError, match="500"):
        client(api).variable("example-org/beta")


# Coverage and jobs


def test_covered_keeps_listed_repositories_of_any_visibility(capsys):
    api = Api()
    api.add("GET", "/repos/example-org/alpha", {"private": False, "visibility": "public"})
    api.add("GET", "/repos/example-org/beta", {"private": True, "visibility": "private"})
    assert monitor.covered(client(api), SETTINGS) == ["example-org/alpha", "example-org/beta"]
    assert [call[1] for call in api.calls if call[0] == "GET"][-2:] == [
        "/repos/example-org/alpha",
        "/repos/example-org/beta",
    ]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("status", [404, 500])
def test_covered_fails_closed_on_a_listed_repository_it_cannot_read(status):
    api = Api()
    api.add("GET", "/repos/example-org/alpha", {"private": True})
    api.add("GET", "/repos/example-org/beta", status)
    with pytest.raises(monitor.ApiError, match=str(status)):
        monitor.covered(client(api), SETTINGS)


def test_covered_finds_every_installed_repository():
    api = Api()
    api.add(
        "GET", "/app/installations?per_page=100&page=1", [{"account": {"login": "example-org"}}]
    )
    api.add(
        "GET",
        "/installation/repositories?per_page=100&page=1",
        {
            "repositories": [
                {"full_name": "example-org/alpha", "private": False},
                {"full_name": "example-org/beta", "private": True, "visibility": "private"},
                {"full_name": "example-org/gamma", "private": True, "visibility": "internal"},
            ]
        },
    )
    chosen = settings(ENGSYS_MONITOR_REPOSITORIES="all")
    assert monitor.covered(client(api, chosen), chosen) == [
        "example-org/alpha",
        "example-org/beta",
        "example-org/gamma",
    ]


def run_answer(identifier, *, attempt=1, path=".github/workflows/ci.yml", pulls=(), **extra):
    return {
        "id": identifier,
        "run_attempt": attempt,
        "head_sha": "a" * 40,
        "head_branch": "feature",
        "path": path,
        "pull_requests": [{"number": n, "head": {"sha": "b" * 40}} for n in pulls],
        **extra,
    }


def job(status, labels, created=NOW - 100, started=None):
    found = {"status": status, "labels": labels, "created_at": iso(created)}
    if started is not None:
        found["started_at"] = iso(started)
    return found


def add_runs(api, name, queued=(), running=(), jobs=None):
    base = f"/repos/{name}/actions/runs"
    for status, runs in (("queued", queued), ("in_progress", running)):
        api.add(
            "GET",
            f"{base}?status={status}&per_page=100&page=1",
            {"total_count": len(runs), "workflow_runs": list(runs)},
        )
    for identifier, items in (jobs or {}).items():
        api.add(
            "GET", f"{base}/{identifier}/jobs?filter=latest&per_page=100&page=1", {"jobs": items}
        )


def test_scan_finds_the_oldest_wait_the_latest_start_and_waiting_runs():
    api = Api()
    add_runs(
        api,
        "example-org/alpha",
        queued=[run_answer(1, pulls=(7,)), run_answer(2)],
        running=[run_answer(2), run_answer(3), run_answer(4)],
        jobs={
            1: [
                job("queued", ["engsys-vm"], created=NOW - 50),
                job("queued", ["engsys-vm"], created=NOW - 900),
                job("queued", ["engsys-vm"], created=NOW - 60),
            ],
            2: [job("queued", ["ubuntu-24.04"]), job("completed", ["engsys-host"])],
            3: [
                job("in_progress", ["engsys-host"], started=NOW - 30),
                job("in_progress", ["engsys-host"], started=NOW - 5),
                job("in_progress", ["engsys-host"], started=NOW - 40),
                job("in_progress", ["engsys-vm"]),
                job("queued", ["self-hosted"]),
            ],
            4: [job("queued", ["engsys-host"], created=NOW - 10)],
        },
    )
    add_runs(api, "example-org/beta")
    jobs = monitor.scan(
        client(api), ["example-org/alpha", "example-org/beta"], {"engsys-vm", "engsys-host"}
    )
    assert jobs.oldest == {"engsys-vm": NOW - 900, "engsys-host": NOW - 10}
    assert jobs.started == {"engsys-host": NOW - 5}
    assert [item["id"] for item in jobs.waiting] == [1, 3, 4]
    assert jobs.waiting[0] == {
        "repository": "example-org/alpha",
        "id": 1,
        "attempt": 1,
        "head_sha": "a" * 40,
        "branch": "feature",
        "workflow": "ci.yml",
        "pull": 7,
        "pull_head": "b" * 40,
        "fork": False,
        "stage": "recorded",
    }
    assert jobs.waiting[1]["pull"] is None
    assert jobs.waiting[1]["pull_head"] is None


def test_record_handles_missing_pull_requests_and_branches():
    item = monitor.record("example-org/alpha", {**run_answer(5, attempt=2), "pull_requests": None})
    assert item["pull"] is None
    assert item["attempt"] == 2
    del_branch = run_answer(5)
    del del_branch["head_branch"]
    assert monitor.record("example-org/alpha", del_branch)["branch"] is None


def test_online_looks_for_an_online_runner_with_the_label():
    api = Api(owners=("example-org", "other-org"))
    runners = {
        "example-org": [
            {"status": "online", "labels": [{"name": "engsys-other"}]},
            {"status": "offline", "labels": [{"name": "engsys-host"}]},
        ],
        "other-org": [{"status": "online", "labels": [{"name": "engsys-host"}]}],
    }
    for owner, items in runners.items():
        api.add("GET", f"/orgs/{owner}/actions/runners?per_page=100&page=1", {"runners": items})
    github = client(api)
    assert monitor.online(github, ["example-org", "other-org"], "engsys-host") is True
    assert monitor.online(github, ["example-org"], "engsys-host") is False
    assert monitor.online(github, [], "engsys-host") is False


# Metrics


def test_samples_read_one_metric_with_labels():
    text = (
        "# HELP engsys_vm_busy VMs.\n"
        "engsys_vm_busy nope\n"
        "engsys_vm_busy 2\n"
        "engsys_vm_busy\n"
        '  engsys_vm_busy{pool="a",x="q\\"uote"} 1e1 1700000000\n'
        "engsys_vm_busy_total 9\n"
        "engsys_vm_busy NaN\n"
        "engsys_vm_busy +Inf\n"
        "other 1\n"
    )
    assert monitor.samples(text, "engsys_vm_busy") == [
        ({}, 2.0),
        ({"pool": "a", "x": 'q\\"uote'}, 10.0),
    ]


def test_scrape_reads_an_endpoint_or_returns_none():
    seen = []

    def opener(request, timeout):
        seen.append((request.full_url, request.get_header("User-agent"), timeout))
        return Response(b"a 1\n")

    assert monitor.scrape("http://vm.example.org/m", opener) == "a 1\n"
    assert seen == [("http://vm.example.org/m", "engsys-monitor", 10)]
    for error in (OSError("down"), ValueError("bad"), monitor.http.client.BadStatusLine("x")):

        def failing(request, timeout, error=error):
            raise error

        assert monitor.scrape("http://vm.example.org/m", failing) is None
    assert monitor.scrape("http://vm.example.org/m", lambda r, timeout: Response(b"\xff")) is None


def test_scrape_bounds_what_it_reads(monkeypatch):
    monkeypatch.setattr(monitor, "SCRAPE_BYTES", 3)
    assert monitor.scrape("http://x.example.org", lambda r, timeout: Response(b"abcdef")) == "abc"


# State


def test_state_round_trips_with_owner_only_mode(tmp_path):
    path = tmp_path / "state.json"
    assert monitor.load_state(path) == monitor.State()
    state = monitor.State(
        pools={"vm": monitor.PoolState(since=1.0, down=True, canary_run=5, canary="success")},
        fallback=True,
        restarts={"example-org/alpha#1": {"id": 1}},
        restarted=["example-org/alpha#0"],
    )
    monitor.save_state(path, state)
    assert path.stat().st_mode & 0o777 == 0o600
    assert monitor.load_state(path) == state
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "saved",
    [
        [],
        {"pools": {}, "fallback": False, "restarts": {}},
        {"pools": {"vm": {"bad": 1}}, "fallback": False, "restarts": {}, "restarted": []},
        {"pools": [], "fallback": False, "restarts": {}, "restarted": []},
        {"pools": {}, "fallback": False, "restarts": 5, "restarted": []},
        {"pools": {}, "fallback": False, "restarts": {}, "restarted": 5},
    ],
)
def test_load_state_rejects_invalid_files(tmp_path, saved):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(saved))
    with pytest.raises(monitor.SettingsError, match="state file is invalid"):
        monitor.load_state(path)


def test_load_state_reads_fallback_only_when_true(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"pools": {}, "fallback": 1, "restarts": {}, "restarted": []}))
    assert monitor.load_state(path).fallback is False


def test_write_atomic_removes_its_temporary_file_on_failure(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("disk")

    monkeypatch.setattr(monitor.os, "replace", fail)
    with pytest.raises(OSError):
        monitor.write_atomic(tmp_path / "x", "data", 0o644)
    assert list(tmp_path.iterdir()) == []


def test_write_atomic_sets_the_mode(tmp_path):
    monitor.write_atomic(tmp_path / "x", "data", 0o644)
    assert (tmp_path / "x").read_text() == "data"
    assert (tmp_path / "x").stat().st_mode & 0o777 == 0o644


# Down conditions


def vm_text(generated=NOW - 10, busy=0, demand=None):
    text = f"engsys_vm_generated_timestamp_seconds {generated}\nengsys_vm_busy {busy}\n"
    if demand is not None:
        text += f"engsys_vm_oldest_demand_timestamp_seconds {demand}\n"
    return text


def host_text(generated=NOW - 10, online=None, pool="engsys-host"):
    text = f'engsys_metrics_generated_timestamp_seconds{{runner="r",pool="{pool}"}} {generated}\n'
    if online is not None:
        text += f'engsys_runner_online{{pool="{pool}"}} {online}\n'
    return text


def check(pool, texts, jobs=None, reachable=True, state=None, chosen=SETTINGS):
    state = state or monitor.PoolState()
    held = monitor.conditions(pool, chosen, texts, jobs or monitor.Jobs(), reachable, state, NOW)
    return held, state


def test_a_healthy_vm_pool_holds_nothing_and_starts_its_clock():
    held, state = check(VM, [vm_text(busy=1)])
    assert held == []
    assert state.taken == NOW
    assert state.busy == 1


def test_vm_scrape_and_stale_conditions():
    assert check(VM, [None])[0] == ["scrape"]
    assert check(VM, [])[0] == ["scrape"]
    assert check(VM, [None, vm_text(generated=NOW - 121)])[0] == ["stale"]
    assert check(VM, [None, vm_text(generated=NOW - 120)])[0] == []
    assert check(VM, ["", vm_text(generated=NOW - 200), vm_text()])[0] == []


def test_vm_queue_condition_needs_old_demand_and_no_job_taken():
    old = monitor.PoolState(taken=NOW - 601, busy=2)
    assert check(VM, [vm_text(busy=2, demand=NOW - 601)], state=old)[0] == ["queue"]
    for demand, taken in ((NOW - 600, NOW - 601), (NOW - 601, NOW - 600)):
        state = monitor.PoolState(taken=taken, busy=2)
        assert check(VM, [vm_text(busy=2, demand=demand)], state=state)[0] == []


def test_vm_queue_uses_the_oldest_demand_of_any_endpoint():
    state = monitor.PoolState(taken=NOW - 1000, busy=0)
    texts = [vm_text(demand=NOW - 10), vm_text(demand=NOW - 700)]
    assert check(VM, texts, state=state)[0] == ["queue"]


def test_vm_queue_counts_a_busy_rise_or_a_started_job_as_taken():
    state = monitor.PoolState(taken=NOW - 1000, busy=1)
    held, state = check(VM, [vm_text(busy=1), vm_text(busy=1, demand=NOW - 700)], state=state)
    assert held == []
    assert state.taken == NOW
    assert state.busy == 2
    state = monitor.PoolState(taken=NOW - 1000, busy=3)
    jobs = monitor.Jobs(started={"engsys-vm": NOW - 20})
    held, state = check(VM, [vm_text(busy=1, demand=NOW - 700)], jobs=jobs, state=state)
    assert held == []
    assert state.taken == NOW - 20
    assert state.busy == 1


def test_vm_queue_ignores_the_host_pools_jobs_and_api_waits():
    state = monitor.PoolState(taken=NOW - 1000, busy=0)
    jobs = monitor.Jobs(oldest={"engsys-vm": NOW - 5000}, started={"engsys-host": NOW})
    assert check(VM, [vm_text()], jobs=jobs, state=state)[0] == []
    assert state.taken == NOW - 1000


def test_vm_condition_ignores_canary_success_and_reports_failure():
    assert check(VM, [vm_text()], state=monitor.PoolState(canary="success"))[0] == []
    assert check(VM, [None], state=monitor.PoolState(canary="failure"))[0] == ["scrape", "canary"]


def test_host_pool_reads_only_its_own_listeners():
    assert check(HOST, [host_text()])[0] == []
    assert check(HOST, [host_text(pool="engsys-other")])[0] == ["stale"]
    assert check(HOST, [host_text(generated=NOW - 121)])[0] == ["stale"]
    assert check(HOST, [None])[0] == ["scrape"]


def test_host_pool_is_offline_by_github_or_by_its_metrics():
    assert check(HOST, [host_text()], reachable=False)[0] == ["offline"]
    assert check(HOST, [host_text(online=0)])[0] == ["offline"]
    assert check(HOST, [host_text(online=1), host_text(online=0)])[0] == []
    assert check(HOST, [host_text(online=0, pool="engsys-other")])[0] == ["stale"]


def test_host_queue_condition_reads_github_jobs():
    jobs = monitor.Jobs(oldest={"engsys-host": NOW - 601})
    state = monitor.PoolState(taken=NOW - 601)
    assert check(HOST, [host_text()], jobs=jobs, state=state)[0] == ["queue"]
    jobs.started["engsys-host"] = NOW - 100
    held, state = check(HOST, [host_text()], jobs=jobs, state=monitor.PoolState(taken=NOW - 601))
    assert held == []
    assert state.taken == NOW - 100
    assert state.busy is None
    assert check(HOST, [host_text()], jobs=jobs)[0] == []


def test_taken_starts_at_zero_when_recorded_so():
    state = monitor.PoolState(taken=0.0, busy=0)
    held, state = check(VM, [vm_text(demand=NOW - 700)], state=state)
    assert held == ["queue"]
    assert state.taken == 0.0


# Moving between up and down


def test_a_pool_goes_down_after_its_condition_holds_long_enough():
    state = monitor.PoolState()
    assert monitor.advance(state, ["stale"], SETTINGS, NOW, canary=True) is None
    assert (state.since, state.down) == (NOW, False)
    assert monitor.advance(state, ["queue"], SETTINGS, NOW + 299, canary=True) is None
    assert state.since == NOW
    state.canary, state.canary_at, state.canary_run = "failure", 1.0, 3
    assert monitor.advance(state, ["stale"], SETTINGS, NOW + 300, canary=True) == "down"
    assert state.down is True
    assert (state.canary, state.canary_at, state.canary_run) == (None, None, None)
    assert monitor.advance(state, ["stale"], SETTINGS, NOW + 400, canary=True) is None


def test_a_brief_condition_resets():
    state = monitor.PoolState()
    monitor.advance(state, ["stale"], SETTINGS, NOW, canary=True)
    assert monitor.advance(state, [], SETTINGS, NOW + 100, canary=True) is None
    assert (state.since, state.down, state.clear_since) == (None, False, None)
    monitor.advance(state, ["stale"], SETTINGS, NOW + 200, canary=True)
    assert state.since == NOW + 200


def test_a_down_pool_recovers_after_its_canary_and_the_recovery_time():
    state = monitor.PoolState(since=NOW - 1000, down=True, clear_since=NOW - 5)
    assert monitor.advance(state, ["stale"], SETTINGS, NOW, canary=True) is None
    assert state.clear_since is None
    assert monitor.advance(state, [], SETTINGS, NOW, canary=True) is None
    assert (state.since, state.clear_since) == (None, NOW)
    assert monitor.advance(state, [], SETTINGS, NOW + 900, canary=True) is None
    state.canary, state.canary_at = "success", NOW
    assert monitor.advance(state, [], SETTINGS, NOW + 899, canary=True) is None
    assert monitor.advance(state, [], SETTINGS, NOW + 900, canary=True) == "up"
    assert (state.down, state.clear_since, state.canary, state.canary_at) == (
        False,
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("canary_at", "canary_run"),
    [(NOW - 1, None), (NOW + 10, 7), (None, None)],
)
def test_recovery_needs_the_latest_canary_to_pass_after_the_pool_cleared(canary_at, canary_run):
    """An older pass, or a newer canary that has not ended, never ends a fallback."""
    state = monitor.PoolState(
        down=True, clear_since=NOW, canary="success", canary_at=canary_at, canary_run=canary_run
    )
    assert monitor.advance(state, [], SETTINGS, NOW + 900, canary=True) is None
    assert state.down is True


def test_alert_only_recovery_needs_no_canary():
    state = monitor.PoolState(down=True, clear_since=NOW - 900)
    assert monitor.advance(state, [], SETTINGS, NOW, canary=False) == "up"
    state = monitor.PoolState(down=True, clear_since=NOW - 899)
    assert monitor.advance(state, [], SETTINGS, NOW, canary=False) is None


# Canary


def canary_api(**runs):
    api = Api()
    api.add(
        "GET",
        "/repos/example-org/alpha",
        {"default_branch": "main", "private": False, "visibility": "public"},
    )
    api.add(
        "POST",
        "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches",
        {"workflow_run_id": 41},
    )
    for identifier, answer in runs.items():
        api.add("GET", f"/repos/example-org/alpha/actions/runs/{identifier[1:]}", answer)
    return api


@pytest.mark.parametrize(
    "answer",
    [
        {"default_branch": "trunk", "private": False, "visibility": "public"},
        {"default_branch": "trunk", "private": True, "visibility": "private"},
        {"default_branch": "trunk", "private": True, "visibility": "internal"},
        {"default_branch": "trunk"},
    ],
)
def test_canary_dispatches_in_a_repository_of_any_visibility(answer):
    api = canary_api()
    api.add("GET", "/repos/example-org/alpha", answer)
    state = monitor.PoolState(down=True)
    monitor.run_canary(client(api), VM, state, SETTINGS, NOW)
    assert state.canary_run == 41
    dispatched = [call for call in api.actions() if call[0] == "POST"]
    assert [call[2]["ref"] for call in dispatched] == ["trunk"]


def test_canary_fails_closed_when_its_repository_cannot_be_read():
    api = Api()
    api.add("GET", "/repos/example-org/alpha", 404)
    with pytest.raises(monitor.ApiError, match="404"):
        monitor.run_canary(client(api), VM, monitor.PoolState(down=True), SETTINGS, NOW)
    assert [call[0] for call in api.actions()] == ["GET"]


def test_a_passing_canary_is_kept_until_recovery_reads_it():
    """A pass after the pool cleared is not replaced, so the next pass can recover."""
    api = canary_api()
    state = monitor.PoolState(
        down=True, clear_since=NOW - 100, canary="success", canary_at=NOW - 50
    )
    monitor.run_canary(client(api), VM, state, SETTINGS, NOW + 10_000)
    assert api.actions() == []
    assert monitor.advance(state, [], SETTINGS, NOW + 10_000, canary=True) == "up"


def test_canary_starts_a_run_on_the_pool(capsys):
    api = canary_api()
    state = monitor.PoolState(down=True)
    monitor.run_canary(client(api), VM, state, SETTINGS, NOW)
    assert (state.canary_run, state.canary_at, state.canary) == (41, NOW, None)
    assert api.actions() == [
        ("GET", "/repos/example-org/alpha", None),
        (
            "POST",
            "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches",
            {"ref": "main", "inputs": {"pool": "vm"}, "return_run_details": True},
        ),
    ]
    assert "Started the vm pool's canary run 41 in example-org/alpha." in capsys.readouterr().out


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
def test_canary_records_a_completed_run_and_waits_for_the_interval(capsys, conclusion):
    api = canary_api(r40={"status": "completed", "conclusion": conclusion})
    state = monitor.PoolState(down=True, canary_run=40, canary_at=NOW - 899)
    monitor.run_canary(client(api), HOST, state, SETTINGS, NOW)
    expected = "success" if conclusion == "success" else "failure"
    assert (state.canary, state.canary_run, state.canary_at) == (expected, None, NOW - 899)
    assert len(api.actions()) == 1
    assert f"The host pool's canary run 40 ended: {expected}." in capsys.readouterr().out
    monitor.run_canary(client(api), HOST, state, SETTINGS, NOW + 1)
    assert state.canary_run == 41


def test_canary_waits_for_a_running_run():
    api = canary_api(r40={"status": "queued"})
    state = monitor.PoolState(down=True, canary_run=40, canary_at=NOW - 899)
    monitor.run_canary(client(api), VM, state, SETTINGS, NOW)
    assert (state.canary, state.canary_run) == (None, 40)
    assert len(api.actions()) == 1


def test_canary_times_out_and_cancels_a_run_no_runner_takes(capsys):
    api = canary_api(r40={"status": "queued"})
    api.add("POST", "/repos/example-org/alpha/actions/runs/40/cancel", 409)
    state = monitor.PoolState(down=True, canary_run=40, canary_at=NOW - 900)
    monitor.run_canary(client(api), VM, state, SETTINGS, NOW)
    assert state.canary == "failure"
    assert (state.canary_run, state.canary_at) == (41, NOW)
    assert ("POST", "/repos/example-org/alpha/actions/runs/40/cancel", None) in api.actions()
    assert "The vm pool's canary run 40 timed out." in capsys.readouterr().out


@pytest.mark.parametrize("answer", [None, {"workflow_run_id": "41"}, {"workflow_run_id": True}, []])
def test_canary_needs_a_run_id(answer):
    api = canary_api()
    api.add("POST", "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches", answer)
    state = monitor.PoolState(down=True)
    with pytest.raises(monitor.ApiError, match="no run for the vm pool's canary"):
        monitor.run_canary(client(api), VM, state, SETTINGS, NOW)
    assert state.canary_run is None


def test_cancel_raises_errors_other_than_completed():
    api = Api()
    api.add("POST", "/repos/example-org/alpha/actions/runs/1/cancel", 500)
    with pytest.raises(monitor.ApiError, match="500"):
        monitor.cancel(client(api), "example-org/alpha", 1)
    api.add("POST", "/repos/example-org/alpha/actions/runs/1/cancel", None)
    monitor.cancel(client(api), "example-org/alpha", 1)


# Variables


def test_set_fallback_creates_updates_or_leaves_the_variable(capsys):
    api = Api()
    github = client(api)
    monitor.set_fallback(github, "example-org/alpha", "true")
    monitor.set_fallback(github, "example-org/alpha", None)
    monitor.set_fallback(github, "example-org/alpha", "false")
    body = {"name": "ENGSYS_FALLBACK", "value": "true"}
    assert api.actions() == [
        ("POST", "/repos/example-org/alpha/actions/variables", body),
        ("PATCH", "/repos/example-org/alpha/actions/variables/ENGSYS_FALLBACK", body),
    ]
    assert capsys.readouterr().out == (
        "engsys monitor: Set ENGSYS_FALLBACK=true in example-org/alpha.\n" * 2
    )


def test_clear_fallback_deletes_only_a_present_variable(capsys):
    api = Api()
    api.add("DELETE", "/repos/example-org/alpha/actions/variables/ENGSYS_FALLBACK", None)
    monitor.clear_fallback(client(api), "example-org/alpha", None)
    monitor.clear_fallback(client(api), "example-org/alpha", "true")
    assert api.actions() == [
        ("DELETE", "/repos/example-org/alpha/actions/variables/ENGSYS_FALLBACK", None)
    ]
    assert capsys.readouterr().out == (
        "engsys monitor: Deleted ENGSYS_FALLBACK in example-org/alpha.\n"
    )


# Restarts


def item(**changes):
    return {
        **monitor.record("example-org/alpha", run_answer(9, attempt=2)),
        **changes,
    }


def test_head_is_current_compares_the_pull_request_head():
    api = Api()
    api.add("GET", "/repos/example-org/alpha/pulls/7", {"state": "open", "head": {"sha": "b" * 40}})
    github = client(api)
    assert monitor.head_is_current(github, item(pull=7, pull_head="b" * 40)) is True
    assert monitor.head_is_current(github, item(pull=7, pull_head="c" * 40)) is False
    api.add(
        "GET", "/repos/example-org/alpha/pulls/7", {"state": "closed", "head": {"sha": "b" * 40}}
    )
    assert monitor.head_is_current(github, item(pull=7, pull_head="b" * 40)) is False


def test_head_is_current_compares_the_branch_tip():
    api = Api()
    api.add("GET", "/repos/example-org/alpha/branches/a%2Fb", {"commit": {"sha": "a" * 40}})
    github = client(api)
    assert monitor.head_is_current(github, item(branch="a/b")) is True
    assert monitor.head_is_current(github, item(branch="a/b", head_sha="c" * 40)) is False
    assert monitor.head_is_current(github, item(branch="gone")) is False
    assert monitor.head_is_current(github, item(branch=None)) is False
    assert monitor.head_is_current(github, item(branch="")) is False
    api.add("GET", "/repos/example-org/alpha/branches/feature", 502)
    with pytest.raises(monitor.ApiError, match="502"):
        monitor.head_is_current(github, item())


JOBS_9 = "/repos/example-org/alpha/actions/runs/9/jobs?filter=latest&per_page=100&page=1"


def restart_api(status, conclusion=None, attempt=2, jobs=("queued",)):
    api = Api()
    api.add(
        "GET",
        "/repos/example-org/alpha/actions/runs/9",
        {"status": status, "conclusion": conclusion, "run_attempt": attempt},
    )
    api.add("GET", JOBS_9, {"jobs": [{"status": value, "labels": ["x"]} for value in jobs]})
    api.add("GET", "/repos/example-org/alpha/branches/feature", {"commit": {"sha": "a" * 40}})
    return api


def test_restart_cancels_a_waiting_run_once(capsys):
    api = restart_api("queued")
    record = item()
    assert monitor.restart(client(api), record) is False
    assert record["stage"] == "cancelling"
    assert monitor.restart(client(api), record) is False
    assert [call for call in api.actions() if call[0] == "POST"] == [
        ("POST", "/repos/example-org/alpha/actions/runs/9/cancel", None)
    ]
    assert capsys.readouterr().out == (
        "engsys monitor: Cancelled run 9 in example-org/alpha, attempt 2.\n"
    )


@pytest.mark.parametrize("jobs", [("in_progress", "queued"), ("completed",), ()])
def test_restart_never_cancels_a_run_that_no_longer_only_waits(capsys, jobs):
    api = restart_api("in_progress", jobs=jobs)
    assert monitor.restart(client(api), item()) is True
    assert [call for call in api.actions() if call[0] == "POST"] == []
    assert "no longer waits; it is not restarted" in capsys.readouterr().out


def test_restart_reruns_a_cancelled_run_whose_commit_is_current(capsys):
    api = restart_api("completed", "cancelled")
    assert monitor.restart(client(api), item(stage="cancelling")) is True
    assert api.actions()[-1] == ("POST", "/repos/example-org/alpha/actions/runs/9/rerun", None)
    assert capsys.readouterr().out == "engsys monitor: Reran run 9 in example-org/alpha.\n"


def test_restart_resumes_after_a_rerun_or_a_lost_cancel():
    api = restart_api("queued", attempt=3)
    assert monitor.restart(client(api), item()) is True
    assert [call[0] for call in api.actions()] == ["GET"]
    api = restart_api("completed", "cancelled")
    assert monitor.restart(client(api), item(stage="recorded")) is True
    assert api.actions()[-1][1].endswith("/rerun")


def test_restart_leaves_runs_that_ended_or_moved_on(capsys):
    api = restart_api("completed", "success")
    assert monitor.restart(client(api), item(stage="cancelling")) is True
    assert all(call[0] == "GET" for call in api.actions())
    assert "Run 9 in example-org/alpha ended by itself; it is not rerun." in capsys.readouterr().out
    api = restart_api("completed", "cancelled")
    assert monitor.restart(client(api), item(stage="cancelling", head_sha="c" * 40)) is True
    assert all(call[0] == "GET" for call in api.actions())
    assert "a newer commit has its own run" in capsys.readouterr().out


# Scheduled runs


def test_check_schedules_reports_each_workflows_last_success(capsys):
    chosen = settings(
        ENGSYS_MONITOR_SCHEDULED="example-org/alpha:ci.yml,example-org/beta:ci.yml,"
        "example-org/beta:old.yml,example-org/beta:bad.yml"
    )
    api = Api()
    query = "runs?event=schedule&status=success&per_page=1"
    base = "/repos/example-org"
    api.add(
        "GET",
        f"{base}/alpha/actions/workflows/ci.yml/{query}",
        {"workflow_runs": [{"created_at": iso(NOW - 1209600)}]},
    )
    api.add("GET", f"{base}/beta/actions/workflows/ci.yml/{query}", {"workflow_runs": []})
    api.add(
        "GET",
        f"{base}/beta/actions/workflows/old.yml/{query}",
        {"workflow_runs": [{"created_at": iso(NOW - 1209601)}]},
    )
    api.add("GET", f"{base}/beta/actions/workflows/bad.yml/{query}", {"workflow_runs": [{}]})
    report = monitor.Report(now=NOW, act=True)
    monitor.check_schedules(client(api, chosen), chosen, report)
    assert report.schedules == {
        ("example-org/alpha", "ci.yml"): NOW - 1209600,
        ("example-org/beta", "ci.yml"): None,
        ("example-org/beta", "old.yml"): NOW - 1209601,
    }
    assert report.errors == 1
    err = capsys.readouterr().err
    assert "alpha" not in err.split("Could not")[0]
    assert (
        "engsys monitor: ci.yml in example-org/beta has no successful scheduled run in the "
        "allowed age.\n"
    ) in err
    assert "old.yml in example-org/beta has no successful" in err
    assert "Could not read the scheduled runs of bad.yml in example-org/beta" in err


def test_check_schedules_counts_api_errors():
    api = Api()
    report = monitor.Report(now=NOW, act=True)
    monitor.check_schedules(client(api), SETTINGS, report)
    assert report.errors == 1
    assert report.schedules == {}


# A whole pass


@pytest.fixture
def world():
    """A public and a private repository, healthy metrics, and no jobs."""
    api = Api()
    api.add(
        "GET",
        "/repos/example-org/alpha",
        {"private": False, "default_branch": "main", "visibility": "public"},
    )
    api.add("GET", "/repos/example-org/beta", {"private": True, "visibility": "private"})
    for name in ("alpha", "beta"):
        add_runs(api, f"example-org/{name}")
    api.add(
        "GET",
        "/orgs/example-org/actions/runners?per_page=100&page=1",
        {"runners": [{"status": "online", "labels": [{"name": "engsys-host"}]}]},
    )
    api.add(
        "GET",
        "/repos/example-org/alpha/actions/workflows/ci.yml/runs"
        "?event=schedule&status=success&per_page=1",
        {"workflow_runs": [{"created_at": iso(NOW - 3600)}]},
    )
    api.add(
        "POST",
        "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches",
        {"workflow_run_id": 41},
    )
    pages = {VM.endpoints[0]: vm_text(), HOST.endpoints[0]: host_text()}
    return SimpleNamespace(api=api, pages=pages, saves=[])


def run(world, state, chosen=SETTINGS, now=NOW):
    report = monitor.run_pass(
        chosen,
        state,
        client(world.api, chosen),
        now=now,
        save=lambda: world.saves.append(json.dumps(monitor.asdict(state), sort_keys=True)),
        read=world.pages.get,
    )
    # A monitor pass never reads or writes the operator's force variable.
    assert not any("FORCE" in json.dumps(call) for call in world.api.calls)
    return report


def writes(api):
    return [call for call in api.actions() if call[0] != "GET"]


def queued_pages(api, total, read):
    """GitHub's pages for a queued-run list of TOTAL runs, of which it gives READ."""
    path = "/repos/example-org/alpha/actions/runs?status=queued"
    for page in range(1, read // 100 + 2):
        ids = range((page - 1) * 100, min(page * 100, read))
        api.add(
            "GET",
            f"{path}&per_page=100&page={page}",
            # A page past GitHub's limit reports no runs at all.
            {"total_count": total if ids else 0, "workflow_runs": [{"id": n} for n in ids]},
        )
    return path


@pytest.mark.parametrize(
    ("total", "read", "left_out"),
    [(1038, 1000, 38), (1001, 1000, 1), (1000, 999, 0), (1001, 1001, 0), (1001, 1002, 0)],
)
def test_status_runs_counts_what_github_left_out(total, read, left_out):
    api = Api()
    path = queued_pages(api, total, read)
    runs, missing = monitor.status_runs(client(api), path)
    assert [item["id"] for item in runs] == list(range(read))
    assert missing == left_out


def test_a_pass_reports_a_run_list_that_github_cut_short(world, monkeypatch, capsys):
    monkeypatch.setattr(monitor, "FILTERED_LIMIT", 1)
    base = "/repos/example-org/beta/actions/runs"
    world.api.add(
        "GET",
        f"{base}?status=queued&per_page=100&page=1",
        {"total_count": 3, "workflow_runs": [run_answer(9)]},
    )
    world.api.add(
        "GET",
        f"{base}/9/jobs?filter=latest&per_page=100&page=1",
        {"jobs": [job("queued", ["engsys-host"], created=NOW - 900)]},
    )
    # Only a wait that the pass read from GitHub can raise the host pool's queue condition.
    state = monitor.State(pools={"host": monitor.PoolState(taken=NOW - 900)})
    report = run(world, state)
    assert report.errors == 1
    # The pass goes on with the runs that it did read.
    assert report.pools == {"vm": [], "host": ["queue"]}
    assert (
        "engsys monitor: GitHub left out 2 queued runs of example-org/beta.\n"
        in capsys.readouterr().err
    )


def test_a_healthy_pass_changes_nothing(world, capsys):
    state = monitor.State()
    report = run(world, state)
    assert report.errors == 0
    assert report.pools == {"vm": [], "host": []}
    assert report.down == {"vm": False, "host": False}
    assert (report.repositories, report.fallback, report.restarts) == (2, 0, 0)
    assert report.schedules == {("example-org/alpha", "ci.yml"): NOW - 3600}
    assert writes(world.api) == []
    assert state.fallback is False
    assert set(state.pools) == {"vm", "host"}
    assert capsys.readouterr().out == ""


def test_a_pass_that_cannot_read_github_changes_nothing(world, capsys):
    world.api.add("GET", "/repos/example-org/beta", 500)
    state = monitor.State(pools={"vm": monitor.PoolState(since=1.0)})
    report = run(world, state)
    assert report.errors == 1
    assert report.pools == {}
    assert state == monitor.State(pools={"vm": monitor.PoolState(since=1.0)})
    assert "Could not read GitHub; changing nothing: GitHub returned 500" in capsys.readouterr().err


@pytest.mark.parametrize("broken", ["runners", "variable"])
def test_a_pass_fails_closed_on_any_unreadable_view(world, broken):
    if broken == "runners":
        world.api.add("GET", "/orgs/example-org/actions/runners?per_page=100&page=1", {})
    else:
        world.api.add("GET", "/repos/example-org/alpha/actions/variables/ENGSYS_FALLBACK", 503)
    report = run(world, monitor.State())
    assert report.errors == 1
    assert writes(world.api) == []


def test_a_pass_without_a_host_pool_reads_no_runners(world):
    chosen = settings(ENGSYS_MONITOR_HOST_METRICS=None)
    world.api.add("GET", "/orgs/example-org/actions/runners?per_page=100&page=1", 500)
    state = monitor.State(pools={"host": monitor.PoolState(down=True)})
    report = run(world, state, chosen)
    assert report.errors == 0
    assert set(state.pools) == {"vm"}


def test_a_down_pool_sets_the_fallback_and_restarts_waiting_runs(world, capsys):
    world.pages[VM.endpoints[0]] = None
    add_runs(
        world.api,
        "example-org/alpha",
        queued=[
            run_answer(1),
            run_answer(2, path=".github/workflows/release.yml"),
            run_answer(3),
            run_answer(4),
        ],
        jobs={
            1: [job("queued", ["engsys-vm"])],
            2: [job("queued", ["engsys-vm"])],
            3: [job("queued", ["engsys-vm"])],
            4: [job("queued", ["engsys-host"])],
        },
    )
    world.api.add(
        "GET", "/repos/example-org/beta/actions/variables/ENGSYS_FALLBACK", {"value": "x"}
    )
    world.api.add(
        "GET", "/repos/example-org/alpha/actions/runs/1", {"status": "queued", "run_attempt": 1}
    )
    world.api.add("GET", "/repos/example-org/alpha/actions/runs/3", 500)
    world.api.add(
        "GET", "/repos/example-org/alpha/actions/runs/4", {"status": "queued", "run_attempt": 1}
    )
    state = monitor.State(
        pools={"vm": monitor.PoolState(since=NOW - 300, taken=NOW)},
        restarted=["example-org/alpha#4"],
    )
    report = run(world, state)
    assert report.down == {"vm": True, "host": False}
    assert report.pools["vm"] == ["scrape"]
    assert report.fallback == 2
    assert state.fallback is True
    assert set(state.restarts) == {"example-org/alpha#1", "example-org/alpha#3"}
    assert state.restarts["example-org/alpha#1"]["stage"] == "cancelling"
    assert state.restarts["example-org/alpha#3"]["stage"] == "recorded"
    assert report.restarts == 2
    assert report.errors == 1
    saved = json.loads(world.saves[0])
    assert set(saved["restarts"]) == {"example-org/alpha#1", "example-org/alpha#3"}
    assert all(item["stage"] == "recorded" for item in saved["restarts"].values())
    body = {"name": "ENGSYS_FALLBACK", "value": "true"}
    assert writes(world.api) == [
        ("POST", "/repos/example-org/alpha/actions/variables", body),
        ("PATCH", "/repos/example-org/beta/actions/variables/ENGSYS_FALLBACK", body),
        ("POST", "/repos/example-org/alpha/actions/runs/1/cancel", None),
        (
            "POST",
            "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches",
            {"ref": "main", "inputs": {"pool": "vm"}, "return_run_details": True},
        ),
    ]
    output = capsys.readouterr()
    assert "engsys monitor: The vm pool is down: scrape.\n" in output.err
    assert "Could not restart run 3 in example-org/alpha: GitHub returned 500" in output.err
    assert "Recorded run 1 in example-org/alpha to restart." in output.out
    assert "Recorded run 2" not in output.out


def test_a_pool_shows_conditions_before_it_goes_down(world, capsys):
    world.pages[VM.endpoints[0]] = None
    state = monitor.State()
    report = run(world, state)
    assert report.down["vm"] is False
    assert writes(world.api) == []
    assert capsys.readouterr().out == "engsys monitor: The vm pool shows: scrape.\n"


def test_errors_setting_variables_and_starting_canaries_are_counted(world, capsys):
    world.pages[HOST.endpoints[0]] = None
    world.api.add("POST", "/repos/example-org/alpha/actions/variables", 403)
    world.api.add("POST", "/repos/example-org/beta/actions/variables", None)
    world.api.add("POST", "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches", 422)
    state = monitor.State(pools={"host": monitor.PoolState(since=NOW - 300)})
    report = run(world, state)
    assert report.errors == 2
    assert report.fallback == 1
    err = capsys.readouterr().err
    assert "Could not set ENGSYS_FALLBACK in example-org/alpha: GitHub returned 403" in err
    assert "Could not run the host pool's canary: GitHub returned 422" in err


def test_recovery_deletes_the_fallback_after_the_canary(world, capsys):
    for name in ("alpha", "beta"):
        world.api.add(
            "GET", f"/repos/example-org/{name}/actions/variables/ENGSYS_FALLBACK", {"value": "true"}
        )
    world.api.add("DELETE", "/repos/example-org/alpha/actions/variables/ENGSYS_FALLBACK", None)
    world.api.add("DELETE", "/repos/example-org/beta/actions/variables/ENGSYS_FALLBACK", 500)
    state = monitor.State(
        pools={
            "vm": monitor.PoolState(
                down=True, clear_since=NOW - 900, canary="success", canary_at=NOW - 600, taken=NOW
            ),
            "host": monitor.PoolState(taken=NOW),
        },
        fallback=True,
    )
    report = run(world, state)
    assert report.down == {"vm": False, "host": False}
    assert state.fallback is True
    assert report.fallback == 1
    assert report.errors == 1
    assert [call[0] for call in writes(world.api)] == ["DELETE", "DELETE"]
    output = capsys.readouterr()
    assert "engsys monitor: The vm pool has recovered.\n" in output.out
    assert "Could not delete ENGSYS_FALLBACK in example-org/beta: GitHub returned 500" in output.err
    world.api.add("DELETE", "/repos/example-org/beta/actions/variables/ENGSYS_FALLBACK", None)
    world.api.add("GET", "/repos/example-org/alpha/actions/variables/ENGSYS_FALLBACK", 404)
    run(world, state)
    assert state.fallback is False


def test_a_private_repository_gets_the_same_fallback(world):
    """A private repository waits on the same pools, so it falls back the same way."""
    world.pages[VM.endpoints[0]] = None
    chosen = settings(
        ENGSYS_MONITOR_RESTART="example-org/beta:ci.yml",
        ENGSYS_MONITOR_SCHEDULED="example-org/beta:ci.yml",
        ENGSYS_MONITOR_VM_CANARY="example-org/beta:canary.yml",
    )
    world.api.add(
        "GET",
        "/repos/example-org/beta",
        {"private": True, "visibility": "private", "default_branch": "main"},
    )
    add_runs(
        world.api,
        "example-org/beta",
        queued=[run_answer(6)],
        jobs={6: [job("queued", ["engsys-vm"], created=NOW - 900)]},
    )
    world.api.add(
        "GET", "/repos/example-org/beta/actions/runs/6", {"status": "queued", "run_attempt": 1}
    )
    world.api.add(
        "GET",
        "/repos/example-org/beta/actions/workflows/ci.yml/runs"
        "?event=schedule&status=success&per_page=1",
        {"workflow_runs": [{"created_at": iso(NOW - 7200)}]},
    )
    world.api.add(
        "POST",
        "/repos/example-org/beta/actions/workflows/canary.yml/dispatches",
        {"workflow_run_id": 43},
    )
    state = monitor.State(pools={"vm": monitor.PoolState(since=NOW - 300, taken=NOW)})
    report = run(world, state, chosen)
    assert report.down["vm"] is True
    assert report.schedules == {("example-org/beta", "ci.yml"): NOW - 7200}
    assert set(state.restarts) == {"example-org/beta#6"}
    assert state.pools["vm"].canary_run == 43
    body = {"name": "ENGSYS_FALLBACK", "value": "true"}
    assert writes(world.api) == [
        ("POST", "/repos/example-org/alpha/actions/variables", body),
        ("POST", "/repos/example-org/beta/actions/variables", body),
        ("POST", "/repos/example-org/beta/actions/runs/6/cancel", None),
        (
            "POST",
            "/repos/example-org/beta/actions/workflows/canary.yml/dispatches",
            {"ref": "main", "inputs": {"pool": "vm"}, "return_run_details": True},
        ),
    ]


def test_a_down_pool_restarts_only_covered_runs_where_fallback_is_set(world, capsys):
    fork = {"full_name": "someone/alpha"}
    add_runs(
        world.api,
        "example-org/alpha",
        queued=[run_answer(1), run_answer(5, head_repository=fork)],
        jobs={1: [job("queued", ["engsys-vm"])], 5: [job("queued", ["engsys-vm"])]},
    )
    # The fallback write fails in alpha, so a rerun there would route back to the pool.
    world.api.add("POST", "/repos/example-org/alpha/actions/variables", 403)
    state = monitor.State(
        pools={"vm": monitor.PoolState(since=NOW - 300, taken=NOW)},
        # Saved under an older configuration that also covered beta.
        restarts={"example-org/beta#7": item(id=7, repository="example-org/beta")},
    )
    run(world, state)
    assert state.restarts == {}
    assert not any(call[1].endswith("/cancel") for call in writes(world.api))
    output = capsys.readouterr().out
    assert "Recorded run" not in output
    assert "Dropped the restart of run 7 in example-org/beta: it is no longer covered." in output


@pytest.mark.parametrize(
    ("saved", "fallback"),
    [
        ({}, 403),  # the fallback write fails
        ({"fork": True}, None),
        ({"fork": None}, None),
    ],
)
def test_a_saved_restart_is_not_cancelled_unless_its_rerun_moves(world, capsys, saved, fallback):
    record = item(**saved)
    if "fork" in saved and saved["fork"] is None:
        del record["fork"]  # saved before forks were marked
    if fallback:
        world.api.add("POST", "/repos/example-org/alpha/actions/variables", fallback)
    state = monitor.State(
        pools={"vm": monitor.PoolState(since=NOW - 300, taken=NOW)},
        restarts={"example-org/alpha#9": record},
    )
    run(world, state)
    assert state.restarts == {}
    assert not any(call[1].endswith(("/cancel", "/rerun")) for call in writes(world.api))
    assert "Dropped the restart of run 9 in example-org/alpha: it would not move." in (
        capsys.readouterr().out
    )


def test_a_saved_restart_matches_its_repository_without_case(world):
    world.api.add(
        "GET",
        "/repos/example-org/alpha/actions/runs/9",
        {"status": "completed", "conclusion": "cancelled", "run_attempt": 2},
    )
    world.api.add("GET", "/repos/example-org/alpha/branches/feature", {"commit": {"sha": "a" * 40}})
    world.api.add("POST", "/repos/example-org/alpha/actions/runs/9/rerun", None)
    record = item(repository="Example-Org/Alpha", stage="cancelling")
    state = monitor.State(restarts={"Example-Org/Alpha#9": record})
    run(world, state)
    assert state.restarts == {}
    assert ("POST", "/repos/example-org/alpha/actions/runs/9/rerun", None) in writes(world.api)


def test_record_marks_a_fork_run():
    assert monitor.record("example-org/alpha", run_answer(1))["fork"] is False
    own = run_answer(1, head_repository={"full_name": "Example-Org/Alpha"})
    assert monitor.record("example-org/alpha", own)["fork"] is False
    fork = run_answer(1, head_repository={"full_name": "someone/alpha"})
    assert monitor.record("example-org/alpha", fork)["fork"] is True


def test_restarts_finish_after_recovery(world):
    world.api.add(
        "GET",
        "/repos/example-org/alpha/actions/runs/9",
        {"status": "completed", "conclusion": "cancelled", "run_attempt": 2},
    )
    world.api.add("GET", "/repos/example-org/alpha/branches/feature", {"commit": {"sha": "a" * 40}})
    state = monitor.State(
        restarts={"example-org/alpha#9": item(stage="cancelling")},
        restarted=[f"x#{n}" for n in range(monitor.REMEMBER)],
    )
    run(world, state)
    assert state.restarts == {}
    assert len(state.restarted) == monitor.REMEMBER
    assert state.restarted[-1] == "example-org/alpha#9"
    assert state.restarted[0] == "x#1"
    assert ("POST", "/repos/example-org/alpha/actions/runs/9/rerun", None) in writes(world.api)


def test_an_unexplained_fallback_is_kept_until_every_canary_passes(world, capsys):
    world.api.add(
        "GET", "/repos/example-org/beta/actions/variables/ENGSYS_FALLBACK", {"value": "true"}
    )
    state = monitor.State()
    report = run(world, state)
    assert report.down == {"vm": True, "host": True}
    assert state.fallback is True
    assert all(pool.down for pool in state.pools.values())
    assert all(pool.since == NOW and pool.clear_since is None for pool in state.pools.values())
    assert (
        "POST",
        "/repos/example-org/alpha/actions/variables",
        {"name": "ENGSYS_FALLBACK", "value": "true"},
    ) in writes(world.api)
    assert not any(call[0] == "DELETE" for call in writes(world.api))
    assert "set with no record of why" in capsys.readouterr().err


def test_alert_only_mode_changes_nothing(world, capsys):
    chosen = settings(ENGSYS_MONITOR_ACT="false")
    world.pages[VM.endpoints[0]] = None
    add_runs(
        world.api,
        "example-org/alpha",
        queued=[run_answer(1)],
        jobs={1: [job("queued", ["engsys-vm"])]},
    )
    world.api.add(
        "GET", "/repos/example-org/beta/actions/variables/ENGSYS_FALLBACK", {"value": "true"}
    )
    state = monitor.State(pools={"vm": monitor.PoolState(since=NOW - 300)})
    report = run(world, state, chosen)
    assert report.down["vm"] is True
    assert report.act is False
    assert report.fallback == 1
    assert writes(world.api) == []
    assert state.restarts == {}
    assert world.saves == []
    assert "Alert only: a pool is down, and ENGSYS_FALLBACK is left as it is." in (
        capsys.readouterr().err
    )
    world.pages[VM.endpoints[0]] = vm_text()
    run(world, state, chosen, now=NOW + 1)
    world.pages[VM.endpoints[0]] = vm_text(generated=NOW + 900)
    world.pages[HOST.endpoints[0]] = host_text(generated=NOW + 900)
    run(world, state, chosen, now=NOW + 901)
    assert state.pools["vm"].down is False
    assert writes(world.api) == []


def test_a_pass_with_no_down_pool_and_no_fallback_quietly_clears_nothing(world):
    state = monitor.State(fallback=True)
    run(world, state)
    assert state.fallback is False
    assert writes(world.api) == []


# Metrics output


def test_metrics_report_the_pass():
    report = monitor.Report(
        now=NOW,
        act=True,
        errors=2,
        pools={"vm": ["stale", "canary"]},
        down={"vm": True},
        repositories=3,
        fallback=2,
        restarts=1,
        schedules={("example-org/alpha", "ci.yml"): NOW - 10, ("example-org/beta", "ci.yml"): None},
        schedule_max_age=5,
    )
    text = monitor.metrics(report)
    for line in (
        "# HELP engsys_monitor_generated_timestamp_seconds Unix time of the last monitor pass.",
        "# TYPE engsys_monitor_generated_timestamp_seconds gauge",
        "engsys_monitor_generated_timestamp_seconds 1800000000",
        "engsys_monitor_errors 2",
        "engsys_monitor_act 1",
        "# HELP engsys_monitor_repositories Repositories the monitor covers.",
        "engsys_monitor_repositories 3",
        "engsys_monitor_fallback_repositories 2",
        "engsys_monitor_restarts_pending 1",
        'engsys_monitor_pool_down{pool="vm"} 1',
        'engsys_monitor_pool_condition{pool="vm",condition="scrape"} 0',
        'engsys_monitor_pool_condition{pool="vm",condition="stale"} 1',
        'engsys_monitor_pool_condition{pool="vm",condition="queue"} 0',
        'engsys_monitor_pool_condition{pool="vm",condition="offline"} 0',
        'engsys_monitor_pool_condition{pool="vm",condition="canary"} 1',
        'engsys_monitor_schedule_last_success_timestamp_seconds{repository="example-org/alpha",'
        'workflow="ci.yml"} 1799999990',
        'engsys_monitor_schedule_stale{repository="example-org/alpha",workflow="ci.yml"} 1',
        'engsys_monitor_schedule_stale{repository="example-org/beta",workflow="ci.yml"} 1',
    ):
        assert f"{line}\n" in text
    assert 'last_success_timestamp_seconds{repository="example-org/beta"' not in text
    assert text.count("# TYPE") == len(monitor.METRICS)
    assert text.endswith("\n")


def test_metrics_report_a_fresh_schedule_and_alert_mode():
    report = monitor.Report(
        now=NOW,
        act=False,
        pools={"host": []},
        schedules={("example-org/alpha", "ci.yml"): NOW - 5},
        schedule_max_age=5,
    )
    text = monitor.metrics(report)
    assert "engsys_monitor_act 0\n" in text
    assert "engsys_monitor_errors 0\n" in text
    assert 'engsys_monitor_pool_down{pool="host"} 0\n' in text
    assert (
        'engsys_monitor_schedule_stale{repository="example-org/alpha",workflow="ci.yml"} 0\n'
        in text
    )


# Entry point


@pytest.fixture
def host_files(tmp_path, monkeypatch):
    settings_file = tmp_path / "settings.env"
    settings_file.write_text("".join(f"{key}={value}\n" for key, value in BASE.items()))
    monkeypatch.setattr(monitor, "check_private", lambda key: None)
    return SimpleNamespace(
        settings=settings_file,
        state=tmp_path / "state.json",
        output=tmp_path / "engsys-monitor.prom",
    )


def argv(files):
    return ["--settings", str(files.settings), "--state", str(files.state), str(files.output)]


def test_main_runs_a_pass_and_saves_state_and_metrics(host_files, monkeypatch):
    seen = []

    def run_pass(settings, state, github, *, now, save):
        seen.append((settings, github, now))
        state.fallback = True
        save()
        return monitor.Report(now=now, act=True)

    monkeypatch.setattr(monitor, "run_pass", run_pass)
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: "github") == 0
    assert seen == [(SETTINGS, "github", NOW)]
    assert monitor.load_state(host_files.state).fallback is True
    assert "engsys_monitor_errors 0\n" in host_files.output.read_text()
    assert host_files.output.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("damaged", [b"{", b"\xff", b"[]"])
def test_main_sets_an_invalid_state_file_aside_and_runs_the_pass(
    host_files, monkeypatch, capsys, damaged
):
    seen = []

    def run_pass(settings, state, github, *, now, save):
        seen.append(state)
        return monitor.Report(now=now, act=False)

    monkeypatch.setattr(monitor, "run_pass", run_pass)
    host_files.state.write_bytes(damaged)
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: None) == 1
    assert seen == [monitor.State()]
    [aside] = host_files.state.parent.glob("state.json.invalid-*")
    assert aside.read_bytes() == damaged
    assert monitor.load_state(host_files.state) == monitor.State()
    assert "engsys_monitor_errors 1\n" in host_files.output.read_text()
    assert (
        f"engsys monitor: The monitor state file is invalid: {host_files.state}. "
        f"Starting with no record. The file is kept as {aside}.\n"
    ) in capsys.readouterr().err
    # The next pass has a valid state again.
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: None) == 0


def test_recover_state_keeps_every_invalid_file(tmp_path):
    path = tmp_path / "state.json"
    for damaged in ("{first", "{second"):
        path.write_text(damaged)
        assert monitor.recover_state(path) == (monitor.State(), 1)
    kept = sorted(file.read_text() for file in tmp_path.glob("state.json.invalid-*"))
    assert kept == ["{first", "{second"]


def test_main_counts_an_invalid_state_file_with_the_pass_errors(host_files, monkeypatch):
    monkeypatch.setattr(
        monitor, "run_pass", lambda *a, now, save: monitor.Report(now=now, act=False, errors=2)
    )
    host_files.state.write_text("{")
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: None) == 1
    assert "engsys_monitor_errors 3\n" in host_files.output.read_text()


def test_main_reports_pass_errors(host_files, monkeypatch):
    monkeypatch.setattr(
        monitor, "run_pass", lambda *a, now, save: monitor.Report(now=now, act=True, errors=1)
    )
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: None) == 1


def test_main_fails_closed_on_bad_settings_or_key(host_files, monkeypatch, capsys):
    host_files.settings.write_text("ENGSYS_MONITOR_ACT=maybe\n")
    assert monitor.main(argv(host_files), clock=lambda: NOW) == 1
    assert "engsys monitor: Stopped: Set ENGSYS_MONITOR_APP_ID" in capsys.readouterr().err
    text = host_files.output.read_text()
    assert "engsys_monitor_errors 1\n" in text
    assert "engsys_monitor_generated_timestamp_seconds 1800000000\n" in text
    assert not host_files.state.exists()

    def refuse(key):
        raise monitor.SettingsError("The monitor App's key cannot be read.")

    host_files.settings.write_text("".join(f"{k}={v}\n" for k, v in BASE.items()))
    monkeypatch.setattr(monitor, "check_private", refuse)
    assert monitor.main(argv(host_files), clock=lambda: NOW) == 1
    err = capsys.readouterr().err
    assert "cannot be read" in err
    assert KEY not in err


def test_main_reports_an_unwritable_metrics_file(host_files, monkeypatch, capsys):
    monkeypatch.setattr(
        monitor, "run_pass", lambda *a, now, save: monitor.Report(now=now, act=True)
    )
    host_files.output = host_files.output.parent / "missing" / "x.prom"
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: None) == 1
    assert "Could not write metrics" in capsys.readouterr().err


def test_main_defaults_to_the_installed_paths(monkeypatch):
    seen = []
    monkeypatch.setattr(monitor, "read_env", lambda path: seen.append(path) or {})
    monkeypatch.setattr(monitor, "write_atomic", lambda *args: None)
    assert monitor.main(["/tmp/out.prom"]) == 1
    assert seen == [Path("/etc/engsys/monitor/settings.env")]
    assert monitor.STATE == Path("/var/lib/engsys-monitor/state.json")


def test_the_program_runs_isolated():
    result = subprocess.run(
        ("python3", "-I", monitor.__file__, "--help"),
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"]},
    )
    assert result.returncode == 0
    assert "ENGSYS_FALLBACK" in result.stdout or "usage" in result.stdout


# Further checks of each step's details


def test_a_timed_out_canary_fails_even_when_the_next_cannot_start():
    api = canary_api(r40={"status": "queued"})
    api.add("POST", "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches", 422)
    state = monitor.PoolState(down=True, canary_run=40, canary_at=NOW - 900)
    with pytest.raises(monitor.ApiError):
        monitor.run_canary(client(api), VM, state, SETTINGS, NOW)
    assert (state.canary, state.canary_run, state.canary_at) == ("failure", None, NOW - 900)


def test_check_schedules_counts_each_error_and_goes_on():
    chosen = settings(
        ENGSYS_MONITOR_SCHEDULED="example-org/alpha:a.yml,example-org/alpha:b.yml,"
        "example-org/alpha:c.yml"
    )
    api = Api()
    api.add(
        "GET",
        "/repos/example-org/alpha/actions/workflows/c.yml/runs"
        "?event=schedule&status=success&per_page=1",
        {"workflow_runs": []},
    )
    report = monitor.Report(now=NOW, act=True)
    monitor.check_schedules(client(api, chosen), chosen, report)
    assert report.errors == 2
    assert report.schedules == {("example-org/alpha", "c.yml"): None}


def test_every_failed_step_of_a_pass_is_counted(world, capsys):
    world.pages[HOST.endpoints[0]] = None
    for name in ("alpha", "beta"):
        world.api.add("POST", f"/repos/example-org/{name}/actions/variables", 403)
    world.api.add("POST", "/repos/example-org/alpha/actions/workflows/canary.yml/dispatches", 422)
    world.api.add("GET", "/repos/example-org/alpha/actions/runs/9", 500)
    world.api.add("GET", "/repos/example-org/alpha/actions/runs/8", 500)
    world.api.add(
        "GET",
        "/repos/example-org/alpha/actions/runs/7",
        {"status": "completed", "conclusion": "success", "run_attempt": 2},
    )
    state = monitor.State(
        pools={"host": monitor.PoolState(since=NOW - 300)},
        restarts={
            "example-org/alpha#9": item(stage="cancelling"),
            "example-org/alpha#8": item(id=8, stage="cancelling"),
            "example-org/alpha#7": item(id=7, stage="cancelling"),
        },
    )
    report = run(world, state)
    assert report.errors == 5
    assert set(state.restarts) == {"example-org/alpha#9", "example-org/alpha#8"}
    assert state.restarted == ["example-org/alpha#7"]
    assert "Could not restart run 9 in example-org/alpha" in capsys.readouterr().err


def test_each_failed_delete_is_counted(world):
    for name in ("alpha", "beta"):
        world.api.add(
            "GET", f"/repos/example-org/{name}/actions/variables/ENGSYS_FALLBACK", {"value": "true"}
        )
        world.api.add("DELETE", f"/repos/example-org/{name}/actions/variables/ENGSYS_FALLBACK", 500)
    state = monitor.State(fallback=True)
    report = run(world, state)
    assert report.errors == 2
    assert report.fallback == 2
    assert state.fallback is True


def test_a_down_pools_canary_runs_once_per_interval(world):
    world.pages[VM.endpoints[0]] = None
    state = monitor.State(pools={"vm": monitor.PoolState(down=True)})
    run(world, state)
    assert (state.pools["vm"].canary_run, state.pools["vm"].canary_at) == (41, NOW)
    world.api.add(
        "GET",
        "/repos/example-org/alpha/actions/runs/41",
        {"status": "completed", "conclusion": "success"},
    )
    run(world, state, now=NOW + 899)
    dispatches = [call for call in writes(world.api) if call[1].endswith("/dispatches")]
    assert len(dispatches) == 1
    assert state.pools["vm"].canary == "success"


def test_acting_recovery_waits_for_a_passing_canary(world):
    state = monitor.State(
        pools={"vm": monitor.PoolState(down=True, clear_since=NOW - 900, taken=NOW)},
        fallback=True,
    )
    report = run(world, state)
    assert report.down["vm"] is True


def test_a_pass_reports_its_settings_and_joined_conditions(world, capsys):
    world.pages[HOST.endpoints[0]] = host_text(generated=NOW - 500)
    world.api.add(
        "GET",
        "/orgs/example-org/actions/runners?per_page=100&page=1",
        {"runners": [{"status": "offline", "labels": [{"name": "engsys-host"}]}]},
    )
    state = monitor.State()
    report = run(world, state)
    assert report.schedule_max_age == 1209600
    assert report.pools["host"] == ["stale", "offline"]
    assert capsys.readouterr().out == "engsys monitor: The host pool shows: stale, offline.\n"
    state.pools["host"].since = NOW - 300
    run(world, state)
    assert capsys.readouterr().err == "engsys monitor: The host pool is down: stale, offline.\n"


def test_main_shows_help(capsys):
    with pytest.raises(SystemExit):
        monitor.main(["--help"])
    out = capsys.readouterr().out
    assert "Fall back to GitHub-hosted runners while a self-hosted pool is down." in out
    assert "the metrics textfile to write" in out


def test_main_passes_the_settings_on_and_reads_the_default_state(host_files, monkeypatch):
    seen = []
    monkeypatch.setattr(monitor, "check_private", lambda key: seen.append(("key", key)))
    monkeypatch.setattr(monitor, "load_state", lambda path: seen.append(("state", path)) or None)
    monkeypatch.setattr(monitor, "save_state", lambda path, state: seen.append(("save", path)))
    monkeypatch.setattr(
        monitor, "run_pass", lambda *a, now, save: monitor.Report(now=now, act=True)
    )
    made = []
    arguments = ["--settings", str(host_files.settings), str(host_files.output)]
    assert monitor.main(arguments, clock=lambda: NOW, make=made.append) == 0
    assert made == [SETTINGS]
    assert seen == [
        ("key", Path(KEY)),
        ("state", Path("/var/lib/engsys-monitor/state.json")),
        ("save", Path("/var/lib/engsys-monitor/state.json")),
    ]


def test_main_keeps_what_a_pass_saved_before_it_failed(host_files, monkeypatch):
    def run_pass(settings, state, github, *, now, save):
        state.fallback = True
        save()
        raise OSError("disk")

    monkeypatch.setattr(monitor, "run_pass", run_pass)
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: None) == 1
    assert monitor.load_state(host_files.state).fallback is True
    text = host_files.output.read_text()
    assert "engsys_monitor_errors 1\n" in text
    assert "engsys_monitor_act 0\n" in text


def test_main_counts_a_failure_after_a_pass_with_errors(host_files, monkeypatch):
    monkeypatch.setattr(
        monitor, "run_pass", lambda *a, now, save: monitor.Report(now=now, act=True, errors=2)
    )
    monkeypatch.setattr(monitor, "save_state", lambda path, state: (_ for _ in ()).throw(OSError()))
    assert monitor.main(argv(host_files), clock=lambda: NOW, make=lambda s: None) == 1
    assert "engsys_monitor_errors 3\n" in host_files.output.read_text()


# The operator's force command

FORCE_PATH = "/repos/example-org/{}/actions/variables/ENGSYS_FALLBACK_FORCE"


def force_api(alpha=None, beta=None):
    api = Api()
    api.add("GET", "/repos/example-org/alpha", {"private": False})
    api.add("GET", "/repos/example-org/beta", {"private": True, "visibility": "internal"})
    for name, value in (("alpha", alpha), ("beta", beta)):
        if value is not None:
            api.add("GET", FORCE_PATH.format(name), {"value": value})
    return api


def test_force_dry_run_lists_the_changes_and_writes_nothing(capsys):
    api = force_api(alpha="true")
    assert monitor.force(client(api), SETTINGS, on=True, apply=False) == 0
    assert writes(api) == []
    assert capsys.readouterr().out == (
        "example-org/alpha: ENGSYS_FALLBACK_FORCE is already true.\n"
        "example-org/beta: would set ENGSYS_FALLBACK_FORCE.\n"
    )
    assert monitor.force(client(api), SETTINGS, on=False, apply=False) == 0
    assert writes(api) == []
    assert capsys.readouterr().out == (
        "example-org/alpha: would delete ENGSYS_FALLBACK_FORCE.\n"
        "example-org/beta: ENGSYS_FALLBACK_FORCE is already absent.\n"
    )


def test_force_on_creates_or_updates_the_variable(capsys):
    api = force_api(alpha="false")
    assert monitor.force(client(api), SETTINGS, on=True, apply=True) == 0
    body = {"name": "ENGSYS_FALLBACK_FORCE", "value": "true"}
    assert writes(api) == [
        ("PATCH", FORCE_PATH.format("alpha"), body),
        ("POST", "/repos/example-org/beta/actions/variables", body),
    ]
    assert capsys.readouterr().out == (
        "engsys monitor: Set ENGSYS_FALLBACK_FORCE in example-org/alpha.\n"
        "engsys monitor: Set ENGSYS_FALLBACK_FORCE in example-org/beta.\n"
    )


def test_force_off_deletes_and_counts_failures(capsys):
    api = force_api(alpha="true", beta="true")
    api.add("DELETE", FORCE_PATH.format("alpha"), 500)
    assert monitor.force(client(api), SETTINGS, on=False, apply=True) == 1
    assert writes(api) == [
        ("DELETE", FORCE_PATH.format("alpha"), None),
        ("DELETE", FORCE_PATH.format("beta"), None),
    ]
    output = capsys.readouterr()
    assert output.out == "engsys monitor: Delete ENGSYS_FALLBACK_FORCE in example-org/beta.\n"
    assert output.err == (
        "engsys monitor: Could not delete ENGSYS_FALLBACK_FORCE in example-org/alpha: "
        f"GitHub returned 500 for DELETE {FORCE_PATH.format('alpha')}.\n"
    )


def test_force_never_touches_the_monitors_variable():
    api = force_api()
    monitor.force(client(api), SETTINGS, on=True, apply=True)
    assert not any(call[1].endswith("/ENGSYS_FALLBACK") for call in api.calls)


def test_main_runs_the_force_command(host_files, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(
        monitor,
        "force",
        lambda github, settings, *, on, apply: seen.append((github, settings, on, apply)) or 0,
    )
    keys = []
    monkeypatch.setattr(monitor, "check_private", keys.append)
    settings_args = ["--settings", str(host_files.settings)]
    assert monitor.main(["force", *settings_args, "--on"], make=lambda s: ("gh", s)) == 0
    assert monitor.main(["force", *settings_args, "--off", "--apply"], make=lambda s: "gh") == 0
    assert seen == [(("gh", SETTINGS), SETTINGS, True, False), ("gh", SETTINGS, False, True)]
    assert keys == [Path(KEY), Path(KEY)]
    assert not host_files.output.exists()
    monkeypatch.setattr(monitor, "force", lambda *a, **k: 2)
    assert monitor.main(["force", *settings_args, "--on"], make=lambda s: None) == 1


def test_force_needs_one_direction(capsys):
    for arguments in (["force"], ["force", "--on", "--off"]):
        with pytest.raises(SystemExit):
            monitor.main(arguments)
    with pytest.raises(SystemExit):
        monitor.main(["force", "--help"])
    out = capsys.readouterr().out
    assert "Set or delete ENGSYS_FALLBACK_FORCE in" in out
    assert "make the changes" in out
    assert "monitor.py force" in out


def test_force_stops_on_bad_settings_or_github(host_files, monkeypatch, capsys):
    host_files.settings.write_text("ENGSYS_MONITOR_ACT=maybe\n")
    assert monitor.force_main(["--settings", str(host_files.settings), "--on"]) == 1
    assert capsys.readouterr().err.startswith("engsys monitor: Force stopped: Set ENGSYS_MONITOR")
    host_files.settings.write_text("".join(f"{k}={v}\n" for k, v in BASE.items()))
    api = Api()
    api.add("GET", "/repos/example-org/alpha", 503)
    code = monitor.force_main(
        ["--settings", str(host_files.settings), "--off"], make=lambda s: client(api)
    )
    assert code == 1
    assert "Force stopped: GitHub returned 503" in capsys.readouterr().err


def test_main_reads_the_command_line_by_default(monkeypatch):
    seen = []
    monkeypatch.setattr(monitor.sys, "argv", ["monitor.py", "force", "--on"])
    monkeypatch.setattr(monitor, "force_main", lambda argv, make: seen.append(argv) or 0)
    assert monitor.main() == 0
    assert seen == [["--on"]]
