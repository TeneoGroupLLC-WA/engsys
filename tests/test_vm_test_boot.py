"""The test boot of a new image: the controller's slot, the guest, the launcher, the installer."""

import json
import os
import subprocess
from dataclasses import replace

import pytest

from install import install_vm as installer
from install import vm_controller as vm
from install import vm_guest as guest
from install import vm_launcher as vl
from tests import test_vm_controller, test_vm_launcher
from tests.test_vm_controller import DIGEST, START
from tests.test_vm_guest import NAME, Calls, good, make_net, tar, write_seed

# Their fixtures.
make = test_vm_controller.make
settings = test_vm_controller.settings
make_launcher = test_vm_launcher.make

TOKEN = "0" * 31 + "a"
LINE = f"engsys-vm-test-passed {TOKEN}"


def ask(controller, settings, asked=START, **changes):
    content = {"image": str(settings.image), "sha256": DIGEST, "token": TOKEN} | changes
    controller.request.write_text(json.dumps(content))
    os.utime(controller.request, (asked, asked))


def answer(controller):
    found = json.loads(controller.answer.read_text())
    assert found["token"] == TOKEN and found["sha256"] == DIGEST
    return found["result"], found["reason"]


@pytest.fixture
def boot(make, settings, tmp_path):
    def build(**changes):
        controller, github, launcher, logs = make(request=tmp_path / "test", **changes)
        launcher.console = {0: True}
        launcher.tokens = []

        def start(slot, name, config, memory_mib, disk_gib, image, test=""):
            if "start" in launcher.fail:
                raise OSError("boot failed")
            launcher.tokens.append((config, test))
            launcher.running.add(slot)

        def console_holds(slot, line, since):
            assert since == START
            if "console" in launcher.fail:
                raise OSError("journal unreadable")
            return line == LINE and launcher.console[slot]

        launcher.start = start
        launcher.console_holds = console_holds
        ask(controller, settings)
        return controller, github, launcher, logs

    return build


def test_a_test_vm_that_ends_well_passes(boot):
    controller, github, launcher, _ = boot()
    controller.tick(START)
    assert launcher.tokens == [(vm.TEST_CONFIG, TOKEN)]
    record = controller.slots[0]
    assert (record.runner, record.test, record.digest) == (None, TOKEN, DIGEST)
    assert record.lifetime_sec == vm.TEST_SEC and not record.waiting
    assert vm.load_state(controller.state) == controller.slots
    # Running, it is neither torn down nor started again.
    controller.tick(START)
    assert list(controller.slots) == [0] and len(launcher.tokens) == 1
    assert github.registered == [] and not controller.answer.exists()
    launcher.running.clear()
    controller.tick(START)
    assert answer(controller) == ("pass", "")
    assert controller.slots == {} and controller.counters.teardowns == {}
    # The answered request starts nothing more.
    controller.tick(START)
    assert len(launcher.tokens) == 1


@pytest.mark.parametrize(
    "case,reason",
    [
        ("result", "ended with oom-kill"),
        ("line", "does not hold the line"),
        ("console", "journal unreadable"),
        ("outcome", "unit query failed"),
    ],
)
def test_a_test_vm_that_ends_badly_fails(boot, case, reason):
    controller, _, launcher, _ = boot()
    controller.tick(START)
    launcher.running.clear()
    if case == "result":
        launcher.results = {0: "oom-kill"}
    elif case == "line":
        launcher.console = {0: False}
    else:
        launcher.fail = {case}
    controller.tick(START)
    assert answer(controller)[0] == "fail" and reason in answer(controller)[1]
    assert controller.counters.deaths == {}


def test_a_test_vm_past_its_time_limit_fails(boot):
    times = [START]
    controller, *_ = boot(clock=lambda: times[0])
    controller.tick(START)
    times[0] = START + vm.TEST_SEC
    controller.tick(times[0])
    assert answer(controller) == ("fail", "The test VM was torn down: lifetime.")
    assert controller.slots == {}


def test_a_test_vm_that_cannot_boot_fails(boot):
    controller, _, launcher, _ = boot()
    launcher.fail = {"start"}
    controller.tick(START)
    assert answer(controller)[0] == "fail" and "failed to boot" in answer(controller)[1]
    assert controller.slots == {}


def test_a_controller_restart_fails_the_running_test(boot, settings, tmp_path):
    controller, github, launcher, _ = boot()
    controller.tick(START)
    fresh = vm.Controller(
        settings,
        github,
        launcher,
        state=controller.state,
        limits=controller.limits,
        drain=controller.drain,
        request=controller.request,
        clock=lambda: START,
        log=lambda message: None,
    )
    fresh.tick(START)
    assert answer(fresh) == ("fail", "The test VM was torn down: restart.")
    assert fresh.slots == {} and len(launcher.tokens) == 1


def test_stopping_the_controller_fails_the_running_test(boot):
    controller, *_ = boot()
    controller.tick(START)
    controller.stopping = True
    controller.shutdown()
    assert answer(controller) == ("fail", "The test VM was torn down: stopped.")


@pytest.mark.parametrize("change", [None, {"token": "f" * 32}])
def test_a_withdrawn_request_stops_its_test_vm(boot, settings, change):
    controller, _, launcher, _ = boot()
    controller.tick(START)
    if change is None:
        controller.request.unlink()
    else:
        ask(controller, settings, **change)
    launcher.fail = {"start"}
    controller.tick(START)
    assert 0 in launcher.stopped and controller.slots == {}
    if change is None:
        assert not controller.answer.exists()


def test_a_drain_leaves_a_pending_test_not_run(boot):
    controller, _, launcher, _ = boot()
    controller.drain.write_text("token")
    os.utime(controller.drain, (START, START))
    controller.tick(START)
    assert answer(controller) == ("not run", "No test VM could start: draining.")
    assert launcher.tokens == []


def test_a_pending_test_takes_the_next_slot_before_queued_jobs(boot):
    controller, github, launcher, _ = boot()
    publish = controller.limits
    publish.write_text(json.dumps({"generated": START, "limits": {"vm": 1}}))
    github.jobs = {1: START}
    controller.tick(START)
    assert launcher.tokens == [(vm.TEST_CONFIG, TOKEN)] and github.registered == []


def test_a_queued_job_is_served_while_the_test_vm_runs(boot):
    controller, github, launcher, _ = boot()
    controller.tick(START)
    github.jobs = {1: START}
    controller.tick(START)
    assert len(github.registered) == 1
    assert [test for _, test in launcher.tokens] == [TOKEN, ""]


def test_a_test_waits_for_a_slot_until_its_time_limit(boot, settings):
    controller, _, launcher, _ = boot()
    controller.limits.write_text(json.dumps({"generated": START, "limits": {"vm": 0}}))
    controller.tick(START)
    assert not controller.answer.exists() and launcher.tokens == []
    ask(controller, settings, asked=START - vm.TEST_SEC - 1)
    controller.tick(START)
    assert answer(controller) == ("not run", "No test VM could start: limit.")


def test_a_test_request_stops_no_running_job(boot):
    controller, github, launcher, _ = boot()
    controller.limits.write_text(json.dumps({"generated": START, "limits": {"vm": 1}}))
    test_vm_controller.running(controller, launcher, 0, 5)
    github.status = {5: True}
    job = controller.slots[0].name
    controller.tick(START)
    controller.tick(START)
    assert launcher.stopped == [] and github.removed == []
    assert list(controller.slots) == [0] and controller.slots[0].name == job
    # The test waits for the slot.
    assert launcher.tokens == [] and not controller.answer.exists()


def test_a_full_pool_starts_no_test(boot):
    controller, *_ = boot()
    controller.settings = replace(controller.settings, maximum=0)
    controller.test()
    assert controller.slots == {} and not controller.answer.exists()


def test_a_drain_that_begins_during_the_image_check_starts_no_test(boot):
    holder = {}

    def check(path, digest):
        holder["controller"].drain.write_text("token")
        os.utime(holder["controller"].drain, (START, START))
        return True

    controller, _, launcher, _ = boot(image_check=check)
    holder["controller"] = controller
    controller.test()
    assert answer(controller)[0] == "not run" and launcher.tokens == []


def test_an_image_outside_the_current_folder_or_with_another_digest_fails(boot, settings):
    controller, _, launcher, _ = boot()
    ask(controller, settings, image="/srv/elsewhere/base.qcow2")
    controller.test()
    assert "outside the current image's folder" in answer(controller)[1]
    controller, _, launcher, _ = boot(image_check=lambda path, digest: False)
    controller.answer.unlink()
    controller.test()
    assert "does not match" in answer(controller)[1] and launcher.tokens == []


@pytest.mark.parametrize(
    "change",
    [
        {"token": "x"},
        {"sha256": "x"},
        {"image": "relative"},
        {"image": "/a/../b"},
        {"image": 1},
    ],
)
def test_an_unusable_request_is_ignored(boot, settings, change):
    controller, _, launcher, _ = boot()
    ask(controller, settings, **change)
    assert vm.read_request(controller.request) is None
    controller.test()
    assert launcher.tokens == [] and not controller.answer.exists()


def test_a_result_that_cannot_be_written_is_logged(boot, monkeypatch):
    controller, _, _, logs = boot()

    def fail(*args):
        raise OSError("read-only")

    monkeypatch.setattr(vm, "write_atomic", fail)
    controller.conclude(TOKEN, DIGEST, "pass", "")
    assert logs == ["The test result was not written: read-only", "Test boot: pass."]


def test_the_seed_carries_the_token_to_the_guest(tmp_path):
    assert guest.TEST_PASSED == vm.TEST_PASSED
    assert guest.read_seed(write_seed(tmp_path)).test == ""
    network = json.loads(good()["engsys/network.json"])
    path = tmp_path / "vdb"
    path.write_bytes(vl.seed(NAME, vm.TEST_CONFIG, network, TOKEN))
    assert guest.read_seed(path).test == TOKEN
    for bad in (b"", b"nonsense", b"\xff"):
        with pytest.raises(guest.SeedError, match="invalid test token"):
            guest.read_seed(tar(tmp_path, good() | {"engsys/test": bad}))


@pytest.mark.parametrize("failure", [None, "listener", "network"])
def test_a_test_guest_runs_no_job_and_prints_the_line_only_when_all_works(
    tmp_path, capsys, failure
):
    net = make_net(tmp_path, {"ens3": "52:54:00:e5:00:03"})
    seed = tar(tmp_path, good() | {"engsys/test": TOKEN.encode()})
    listener = (
        guest.TIMEOUT,
        "300",
        guest.RUNUSER,
        "-u",
        "runner",
        "--",
        "/opt/actions-runner/bin/Runner.Listener",
        "--version",
    )
    run = Calls({listener: 1} if failure == "listener" else {})

    def connect():
        if failure == "network":
            raise OSError("certificate verify failed")

    status = guest.main(
        [], run, seed, net, tmp_path / "resolv.conf", lambda _: None, connect=connect
    )
    assert status == (1 if failure else 0)
    assert (LINE in capsys.readouterr().out) is (failure is None)
    assert listener in run.calls
    assert not [call for call in run.calls if "/opt/actions-runner/run.sh" in call]
    assert run.calls[-1] == (guest.SYSTEMCTL, "poweroff", "--no-block")


def test_reach_verifies_the_host(monkeypatch):
    seen = []

    class Plain:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Context:
        def wrap_socket(self, plain, server_hostname):
            seen.append(server_hostname)
            return Plain()

    def connect(address, timeout):
        seen.append((address, timeout))
        return Plain()

    monkeypatch.setattr(guest.ssl, "create_default_context", Context)
    monkeypatch.setattr(guest.socket, "create_connection", connect)
    guest.reach()
    assert seen == [(("api.github.com", 443), 30), "api.github.com"]


@pytest.mark.parametrize("found_at", [1, 5, None])
def test_console_holds_flushes_and_retries(make_launcher, found_at):
    launcher = make_launcher().launcher
    calls, naps = [], []

    def run(args):
        calls.append(tuple(args))
        reads = sum("--output=cat" in call for call in calls)
        output = f"[ 9.1] {LINE}\r\n" if found_at and reads >= found_at else "booting\n"
        return subprocess.CompletedProcess(args, 0, output, "")

    launcher.run = run
    launcher.sleep = naps.append
    assert launcher.console_holds(3, LINE, 12.5) is (found_at is not None)
    assert calls[0] == (vl.JOURNALCTL, "--namespace=engsys-vm", "--sync")
    assert calls[1] == (
        vl.JOURNALCTL,
        "--namespace=engsys-vm",
        "--unit=engsys-vm-slot3.service",
        "--since=@12",
        "--output=cat",
    )
    assert naps == [1] * ((found_at or 5) - 1)


def installer_fakes(monkeypatch, reply, active=True, digest=DIGEST):
    commands, written = [], []

    def command(*args, **kwargs):
        commands.append(args)
        return ""

    def publish(source, target, mode):
        commands.append(("publish", str(target), mode))
        written.append(json.loads(source.read_text()))

    monkeypatch.setattr(installer, "command", command)
    monkeypatch.setattr(installer, "publish", publish)
    monkeypatch.setattr(installer, "controller_active", lambda: active)
    monkeypatch.setattr(installer, "installed_digest", lambda path: digest)
    monkeypatch.setattr(installer, "installed_text", lambda path: reply())
    return commands, written


def reply_with(result, token=TOKEN, sha256=DIGEST):
    return json.dumps({"token": token, "sha256": sha256, "result": result, "reason": "why"})


def test_the_installer_asks_waits_and_withdraws(monkeypatch, tmp_path, capsys):
    replies = ["", reply_with("pass", token="f" * 32), reply_with("pass")]
    commands, written = installer_fakes(monkeypatch, lambda: replies.pop(0))
    image = tmp_path / "base.qcow2"
    naps = []
    installer.test_image(image, naps.append, lambda: 0, TOKEN)
    assert written == [{"image": str(image), "sha256": DIGEST, "token": TOKEN}]
    assert commands[0] == ("publish", str(vm.TEST), "0600")
    assert commands[-1] == ("rm", "-f", "--", str(vm.TEST))
    assert len(naps) == 2 and "Test boot passed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "reply,message",
    [
        (reply_with("fail"), "Test boot fail: why"),
        (reply_with("not run"), "Test boot not run: why"),
        (reply_with("pass", sha256="b" * 64), "Test boot pass"),
        ("", "did not answer"),
    ],
)
def test_the_installer_refuses_anything_but_a_pass(monkeypatch, tmp_path, reply, message):
    commands, _ = installer_fakes(monkeypatch, lambda: reply)
    times = iter([0, installer.TEST_WAIT_SEC])
    with pytest.raises(installer.InstallError, match=message):
        installer.test_image(tmp_path / "i", lambda _: None, lambda: next(times), TOKEN)
    assert commands[-1][0] == "rm"


@pytest.mark.parametrize(
    "image,active,digest,message",
    [
        ("relative", True, DIGEST, "absolute"),
        ("/srv/i", False, DIGEST, "Start engsys-vm.service"),
        ("/srv/i", True, "", "could not be read"),
    ],
)
def test_the_installer_checks_before_it_asks(monkeypatch, image, active, digest, message):
    commands, _ = installer_fakes(monkeypatch, str, active, digest)
    with pytest.raises(installer.InstallError, match=message):
        installer.test_image(installer.Path(image))
    assert commands == []


def test_the_installer_option_only_tests(monkeypatch, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("")
    env.chmod(0o600)
    seen = []
    monkeypatch.setattr(installer, "guard_operator", lambda: None)
    monkeypatch.setattr(installer, "require_ubuntu", lambda *v: None)
    monkeypatch.setattr(installer, "test_image", seen.append)
    monkeypatch.setattr(installer, "install", lambda *a, **k: pytest.fail("installed"))
    args = ["--env-file", str(env), "--test-image", "/srv/i"]
    assert installer.main(args) == 0
    assert seen == [installer.Path("/srv/i")]
    with pytest.raises(SystemExit):
        installer.main([*args, "--apply"])
    assert "--test-image applies alone" in capsys.readouterr().err


def test_a_retried_teardown_keeps_the_first_verdict(boot):
    controller, _, launcher, _ = boot()
    controller.tick(START)
    launcher.running.clear()
    launcher.results = {0: "oom-kill"}
    launcher.fail = {"stop"}
    controller.tick(START)
    assert not controller.answer.exists()
    # The unit is unloaded by now, so systemd would report success.
    launcher.results = {}
    launcher.fail = set()
    controller.tick(START)
    assert answer(controller) == ("fail", "The test VM ended with oom-kill.")
