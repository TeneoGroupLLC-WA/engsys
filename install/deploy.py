"""Deploy the engsys host services from the protected deployment branch.

A root systemd timer runs this file. It fetches the deployment branch over HTTPS with a
short-lived token from a read-only GitHub App and checks the new tip:

- it descends from the last deployed commit, so a deploy never rolls back;
- its tree equals the tree of the source-branch commit it merged.

It then unpacks the tip into a root-owned release folder and has that release's installers
apply it. A release that fails a check or its apply is held until the branch moves or the
settings change. The same commit is applied again when the settings change.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from engsys.config import read_env
from engsys.evidence import EvidenceError

SETTINGS_DIR = Path("/etc/engsys/deploy")
SETTINGS = SETTINGS_DIR / "deploy.env"
# Each present file enables one component. The release's apply step reads them.
COMPONENTS = ("pressure.env", "vm.env", "monitor.env")
# One file for each host runner listener the deploy service upgrades.
RUNNERS = re.compile(r"runner-[a-z0-9][a-z0-9-]{0,62}\.env")
STATE_DIR = Path("/var/lib/engsys-deploy")
REPOSITORY = STATE_DIR / "repository.git"
RELEASES = STATE_DIR / "releases"
STATE = STATE_DIR / "state.json"
# The App's key lives here, where only root can write and the service can see it.
KEY_ROOT = "/etc"
# `--retry` leaves this request and starts the service, so the retry runs under systemd.
RETRY = STATE_DIR / "retry"
RETRY_STARTS = 3
# The settings one run hashes and applies, copied so an edit during the run cannot split them.
SNAPSHOT = STATE_DIR / "settings"
LOCK = STATE_DIR / "lock"
METRICS = "engsys-deploy.prom"
KEEP_RELEASES = 3
FETCH_TIMEOUT_SEC = 300
# Archive exactly the committed files: ignore attributes in the tree that would change, drop
# or convert files after the tree check.
ATTRIBUTES = "* -export-subst -export-ignore -text -eol -ident -filter -working-tree-encoding\n"
API = "https://api.github.com"
API_TIMEOUT_SEC = 30
OPENSSL = "/usr/bin/openssl"
NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
APP_ID = re.compile(r"[1-9][0-9]{0,11}")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
PATH = re.compile(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
COMMIT = re.compile(r"[0-9a-f]{40}")
OUTCOMES = ("deployed", "current", "held", "failed", "error")
OWNER = 0


class DeployError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    repository: str
    app_id: str
    key_file: Path
    source: str
    target: str
    interval_min: int
    exporter: Path | None


def parse(values: dict[str, str]) -> Config:
    """Validate the deploy settings."""
    repository = values.get("ENGSYS_DEPLOY_REPOSITORY", "")
    if not NAME.fullmatch(repository) or ".." in repository.split("/"):
        raise DeployError("Set ENGSYS_DEPLOY_REPOSITORY to OWNER/REPOSITORY.")
    app_id = values.get("ENGSYS_DEPLOY_APP_ID", "")
    if not APP_ID.fullmatch(app_id):
        raise DeployError("Set ENGSYS_DEPLOY_APP_ID to the read-only GitHub App's ID.")
    key = values.get("ENGSYS_DEPLOY_APP_KEY_FILE", "")
    if not PATH.fullmatch(key) or ".." in key.split("/") or not key.startswith(f"{KEY_ROOT}/"):
        raise DeployError("Set ENGSYS_DEPLOY_APP_KEY_FILE to an absolute path under /etc.")
    source = values.get("ENGSYS_DEPLOY_SOURCE_BRANCH", "main")
    target = values.get("ENGSYS_DEPLOY_TARGET_BRANCH", "prod")
    if not BRANCH.fullmatch(source) or not BRANCH.fullmatch(target) or source == target:
        raise DeployError(
            "Set ENGSYS_DEPLOY_SOURCE_BRANCH and ENGSYS_DEPLOY_TARGET_BRANCH to two branch names."
        )
    interval = values.get("ENGSYS_DEPLOY_INTERVAL_MIN", "5")
    if not re.fullmatch(r"[1-9][0-9]?", interval):
        raise DeployError("Set ENGSYS_DEPLOY_INTERVAL_MIN between 1 and 99.")
    exporter = values.get("ENGSYS_METRICS_TEXTFILE_DIR", "")
    if exporter and not PATH.fullmatch(exporter):
        raise DeployError("Set ENGSYS_METRICS_TEXTFILE_DIR to the node exporter textfile path.")
    textfile = Path(exporter) if exporter else None
    return Config(repository, app_id, Path(key), source, target, int(interval), textfile)


def check_private(key: Path) -> None:
    """Each run checks that only root can read the key or change any folder above it, so
    another account cannot swap or move the key between runs."""
    info = key.lstat()
    folders = [folder.lstat() for folder in key.parents]
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != OWNER
        or info.st_mode & 0o077
        or any(
            not stat.S_ISDIR(folder.st_mode)
            or folder.st_uid not in (0, OWNER)
            # Others may write to a sticky folder such as /tmp, but not move what root owns.
            or (folder.st_mode & 0o022 and not folder.st_mode & stat.S_ISVTX)
            for folder in folders
        )
    ):
        raise DeployError(
            f"The App key must be root's, mode 0600, under folders only root can change: {key}."
        )


@dataclass
class State:
    deployed: str | None = None
    settings: str | None = None
    held: str | None = None
    held_settings: str | None = None
    last_success: float | None = None
    counts: dict[str, int] = field(default_factory=dict)


def load_state(path: Path) -> State:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return State()
    if not isinstance(saved, dict) or set(saved) != set(asdict(State())):
        raise DeployError(f"The deploy state file is invalid: {path}.")
    state = State(**saved)
    commits = (state.deployed, state.held)
    if any(value is not None and not COMMIT.fullmatch(str(value)) for value in commits):
        raise DeployError(f"The deploy state file is invalid: {path}.")
    if not isinstance(state.counts, dict) or not all(
        key in OUTCOMES and type(value) is int and value >= 0 for key, value in state.counts.items()
    ):
        raise DeployError(f"The deploy state file is invalid: {path}.")
    return state


def write_atomic(path: Path, content: str, mode: int) -> None:
    with NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}-", delete=False) as out:
        try:
            out.write(content)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
            os.replace(out.name, path)
        except BaseException:
            os.unlink(out.name)
            raise
    # Sync the folder too, so the rename survives a power loss.
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def save_state(path: Path, state: State) -> None:
    write_atomic(path, json.dumps(asdict(state), sort_keys=True) + "\n", 0o600)


def components(folder: Path) -> list[str]:
    """The component settings files present: the fixed ones, then each listener's, sorted."""
    names = [name for name in COMPONENTS if (folder / name).exists()]
    if folder.is_dir():
        names += sorted(path.name for path in folder.iterdir() if RUNNERS.fullmatch(path.name))
    return names


def snapshot(folder: Path, target: Path) -> str:
    """Copy the deploy settings and every component's settings into a fresh root-only folder,
    and return their digest. The run applies the copy it hashed."""
    present = {name: read_env(folder / name) for name in ("deploy.env", *components(folder))}
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(mode=0o700)
    for name, values in present.items():
        text = "".join(f"{key}={value}\n" for key, value in values.items())
        write_atomic(target / name, text, 0o600)
    return hashlib.sha256(json.dumps(present, sort_keys=True).encode()).hexdigest()


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_rs256(key: Path, data: bytes) -> bytes:
    """Sign with the App's RSA key. The standard library has no RSA, so use openssl."""
    try:
        result = subprocess.run(  # nosec B603
            (OPENSSL, "dgst", "-sha256", "-sign", str(key)),
            input=data,
            capture_output=True,
            timeout=API_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DeployError(f"The App key could not sign a token: {error}") from error
    if result.returncode or not result.stdout:
        raise DeployError("The App key could not sign a token.")
    return result.stdout


Opener = Callable[..., object]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the default handler resends the Authorization header to the target."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


open_api = urllib.request.build_opener(NoRedirect()).open


def app_token(
    config: Config,
    *,
    opener: Opener = open_api,
    sign: Callable[[Path, bytes], bytes] = sign_rs256,
    clock: Callable[[], float] = time.time,
) -> str:
    """Get an installation token that can only read the deployed repository. It expires
    within an hour and is never written to disk."""
    now = int(clock())
    header = encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = {"iat": now - 60, "exp": now + 540, "iss": config.app_id}
    body = encode(json.dumps(claims, separators=(",", ":")).encode())
    signed = f"{header}.{body}".encode("ascii")
    jwt = f"{header}.{body}.{encode(sign(config.key_file, signed))}"

    def send(method: str, path: str, payload: object = None) -> dict[str, object]:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(  # noqa: S310 - fixed HTTPS API origin
            API + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {jwt}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "engsys-deploy",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with opener(request, timeout=API_TIMEOUT_SEC) as response:  # type: ignore[attr-defined]
                answer = json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise DeployError(f"GitHub returned {error.code} for {method} {path}.") from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise DeployError(
                f"GitHub could not be reached for {method} {path}: {error}"
            ) from error
        if not isinstance(answer, dict):
            raise DeployError(f"GitHub sent an unexpected answer for {method} {path}.")
        return answer

    installation = send("GET", f"/repos/{config.repository}/installation").get("id")
    if not isinstance(installation, int) or isinstance(installation, bool) or installation < 1:
        raise DeployError("GitHub sent no usable installation ID.")
    granted = send(
        "POST",
        f"/app/installations/{installation}/access_tokens",
        {
            "repositories": [config.repository.split("/")[1]],
            "permissions": {"contents": "read"},
        },
    )
    token = granted.get("token")
    # Tokens may hold dots and hyphens, as in GitHub's newer format, but never whitespace.
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{20,4096}", token):
        raise DeployError("GitHub sent no usable installation token.")
    return token


class Git:
    def __init__(
        self,
        config: Config,
        repository: Path = REPOSITORY,
        credential: Callable[[], str] | None = None,
    ) -> None:
        self.config = config
        self.repository = repository
        self.credential = credential

    def environment(self) -> dict[str, str]:
        return {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.repository.parent),
            "LANG": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }

    def run(self, *args: str, timeout: float = 60, extra: dict[str, str] | None = None) -> bytes:
        return subprocess.run(
            ("git", f"--git-dir={self.repository}", *args),
            check=True,
            capture_output=True,
            env=self.environment() | (extra or {}),
            timeout=timeout,
        ).stdout

    def text(self, *args: str) -> str:
        return self.run(*args).decode().strip()

    def fetch(self) -> None:
        if self.credential is None:
            raise DeployError("No credential to fetch with.")
        if not self.repository.exists():
            self.run("init", "--quiet", "--bare")
        info = self.repository / "info"
        info.mkdir(parents=True, exist_ok=True)
        write_atomic(info / "attributes", ATTRIBUTES, 0o644)
        basic = base64.b64encode(f"x-access-token:{self.credential()}".encode()).decode()
        # The token reaches git through its environment, never its arguments, and only for
        # GitHub. Git follows no redirect, so the header goes nowhere else.
        extra = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            "GIT_CONFIG_KEY_1": "http.followRedirects",
            "GIT_CONFIG_VALUE_1": "false",
            "GIT_ALLOW_PROTOCOL": "https",
        }
        self.run(
            "fetch",
            "--quiet",
            "--no-tags",
            "--prune",
            "--",
            f"https://github.com/{self.config.repository}.git",
            f"+refs/heads/{self.config.target}:refs/deploy/target",
            f"+refs/heads/{self.config.source}:refs/deploy/source",
            timeout=FETCH_TIMEOUT_SEC,
            extra=extra,
        )

    def commit(self, ref: str) -> str:
        return self.text("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")

    def ancestor(self, older: str, newer: str) -> bool:
        try:
            self.run("merge-base", "--is-ancestor", older, newer)
        except subprocess.CalledProcessError as error:
            if error.returncode == 1:
                return False
            raise
        return True

    def tree(self, commit: str) -> str:
        return self.text("rev-parse", "--verify", f"{commit}^{{tree}}")

    def parents(self, commit: str) -> list[str]:
        return self.text("rev-list", "--parents", "-n", "1", commit).split()[1:]

    def archive(self, commit: str) -> bytes:
        return self.run("archive", "--format=tar", commit, "install", "src")


def source_of(git: Git, commit: str) -> str:
    """Return the source-branch commit a deployment-branch commit carries, or explain why it
    carries none."""
    # An earlier fast-forward promotion left a source commit itself at the tip.
    if git.ancestor(commit, "refs/deploy/source"):
        return commit
    # A promotion pull request merges the source commit as the second parent.
    parents = git.parents(commit)
    if len(parents) != 2:
        raise DeployError(f"{commit[:12]} is neither a source commit nor a promotion merge.")
    source = parents[1]
    if git.tree(commit) != git.tree(source):
        raise DeployError(
            f"{commit[:12]} changes files outside {source[:12]}. Promote only from the "
            "source branch, without changes made on the deployment branch."
        )
    if not git.ancestor(source, "refs/deploy/source"):
        raise DeployError(f"{source[:12]} is not on the source branch.")
    return source


def check(git: Git, candidate: str, deployed: str | None) -> str:
    """Return the source commit the candidate deploys, or explain why it cannot deploy."""
    rollback = "Roll back with a reviewed revert on the source branch, then promote it."
    if deployed is not None and not git.ancestor(deployed, candidate):
        raise DeployError(
            f"{candidate[:12]} does not descend from the deployed {deployed[:12]}. {rollback}"
        )
    source = source_of(git, candidate)
    # A merge of an older source commit descends from the deployed tip, yet its files are
    # older. Require the source to move forward too.
    if deployed is not None:
        previous = source_of(git, deployed)
        if not git.ancestor(previous, source):
            raise DeployError(
                f"{source[:12]} does not descend from the deployed source {previous[:12]}. "
                f"{rollback}"
            )
    return source


def stage(git: Git, candidate: str, releases: Path = RELEASES) -> Path:
    """Unpack the candidate's install and src folders into a root-only release folder."""
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    releases.chmod(0o700)
    release = releases / candidate
    if release.is_dir():
        return release
    partial = releases / f".{candidate}.partial"
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(git.archive(candidate))) as archive:
        archive.extractall(partial, filter="data")
    partial.rename(release)
    return release


def prune(releases: Path, keep: str, count: int = KEEP_RELEASES) -> None:
    """Keep the newest releases, always including the one in use."""
    folders = sorted(
        (path for path in releases.iterdir() if COMMIT.fullmatch(path.name) and path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    kept = {keep, *(path.name for path in folders[:count])}
    for path in folders:
        if path.name not in kept:
            shutil.rmtree(path)


def apply(release: Path, settings: Path = SETTINGS_DIR) -> None:
    """Run the release's own installers. The release folder is root-only, so it is safe on the
    module search path."""
    subprocess.run(
        (
            "/usr/bin/python3",
            "-B",
            "-s",
            "-m",
            "install.deploy_apply",
            "--settings-dir",
            str(settings),
        ),
        check=True,
        cwd=release,
        env={
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "PYTHONPATH": f"{release / 'src'}:{release}",
            "LANG": "C.UTF-8",
        },
    )


def metrics(state: State, outcome: str, now: float) -> str:
    lines = [
        "# HELP engsys_deploy_runs_total Deploy runs by outcome.",
        "# TYPE engsys_deploy_runs_total counter",
        *(
            f'engsys_deploy_runs_total{{outcome="{name}"}} {state.counts.get(name, 0)}'
            for name in OUTCOMES
        ),
        "# HELP engsys_deploy_outcome 1 for the outcome of the last run.",
        "# TYPE engsys_deploy_outcome gauge",
        *(f'engsys_deploy_outcome{{outcome="{name}"}} {int(name == outcome)}' for name in OUTCOMES),
        "# HELP engsys_deploy_held 1 while a release is held after a failure.",
        "# TYPE engsys_deploy_held gauge",
        f"engsys_deploy_held {int(state.held is not None)}",
        "# HELP engsys_deploy_generated_timestamp_seconds When the last run ended.",
        "# TYPE engsys_deploy_generated_timestamp_seconds gauge",
        f"engsys_deploy_generated_timestamp_seconds {now:.0f}",
    ]
    if state.last_success is not None:
        lines += [
            "# HELP engsys_deploy_last_success_timestamp_seconds When a release last deployed.",
            "# TYPE engsys_deploy_last_success_timestamp_seconds gauge",
            f"engsys_deploy_last_success_timestamp_seconds {state.last_success:.0f}",
        ]
    return "\n".join(lines) + "\n"


@contextmanager
def locked(path: Path) -> Iterator[bool]:
    """Yield whether this run holds the deploy lock."""
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def deploy(
    config: Config,
    git: Git,
    state: State,
    digest: str,
    *,
    stage_release: Callable[[str], Path],
    apply_release: Callable[[Path], None],
    now: Callable[[], float] = time.time,
) -> str:
    """One deploy pass. Returns its outcome and updates the state in place."""
    try:
        git.fetch()
        candidate = git.commit("refs/deploy/target")
    except (subprocess.SubprocessError, OSError, DeployError) as error:
        print(f"Could not fetch {config.target}: {error}", file=sys.stderr)
        return "error"
    if (candidate, digest) == (state.deployed, state.settings):
        return "current"
    if (candidate, digest) == (state.held, state.held_settings):
        return "held"
    try:
        source = check(git, candidate, state.deployed)
        release = stage_release(candidate)
    except (subprocess.SubprocessError, OSError, tarfile.TarError) as error:
        print(f"Could not stage {candidate[:12]}: {error}", file=sys.stderr)
        return "error"
    except DeployError as error:
        print(f"Holding {candidate[:12]}: {error}", file=sys.stderr)
        state.held, state.held_settings = candidate, digest
        return "failed"
    print(f"Deploying {candidate[:12]} (source {source[:12]}).")
    try:
        apply_release(release)
    except (subprocess.SubprocessError, OSError) as error:
        print(f"Holding {candidate[:12]}: its apply failed: {error}", file=sys.stderr)
        state.held, state.held_settings = candidate, digest
        # A partial apply leaves the host matching no recorded settings, so any settings,
        # even the ones deployed before, apply again.
        state.settings = None
        return "failed"
    state.deployed, state.settings = candidate, digest
    state.held = state.held_settings = None
    state.last_success = now()
    print(f"Deployed {candidate[:12]}.")
    return "deployed"


def staging(state: State, git: Git, commit: str) -> Path:
    """Forget the deployed settings on disk before staging, and so before any change to the
    host, so a run that stops partway, even by a reboot, never leaves a record that the host
    matches them. A failure here is an error, not a hold."""
    state.settings = None
    save_state(STATE, state)
    return stage(git, commit)


def run(*, now: Callable[[], float] = time.time) -> int:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE_DIR.chmod(0o700)
    with locked(LOCK) as owner:
        if not owner:
            print("Another deploy is running.")
            return 0
        # Read the settings once: fetch, apply and the recorded digest all use this copy.
        digest = snapshot(SETTINGS_DIR, SNAPSHOT)
        config = parse(read_env(SNAPSHOT / "deploy.env"))
        state = load_state(STATE)
        if RETRY.exists():
            state.held = state.held_settings = None
            RETRY.unlink(missing_ok=True)
        git = Git(config, credential=lambda: app_token(config))
        try:
            check_private(config.key_file)
        except (DeployError, OSError) as error:
            print(f"Cannot use the App key: {error}", file=sys.stderr)
            outcome = "error"
        else:
            outcome = deploy(
                config,
                git,
                state,
                digest,
                stage_release=lambda commit: staging(state, git, commit),
                apply_release=lambda release: apply(release, SNAPSHOT),
                now=now,
            )
        state.counts[outcome] = state.counts.get(outcome, 0) + 1
        save_state(STATE, state)
        if state.deployed is not None and RELEASES.is_dir():
            prune(RELEASES, state.deployed)
        if config.exporter is not None:
            write_atomic(config.exporter / METRICS, metrics(state, outcome, now()), 0o644)
    return 1 if outcome in ("failed", "error") else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--retry", action="store_true", help="clear a held release and try it again"
    )
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print("Run the deploy service as root.", file=sys.stderr)
        return 1
    try:
        if args.retry:
            # Run the retry as the service, so maintenance checks and the lock see it.
            STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_atomic(RETRY, "", 0o600)
            # A start merges into a run already past its request check, so start again while
            # the request is still there.
            for _ in range(RETRY_STARTS):
                code = subprocess.run(
                    ("systemctl", "start", "engsys-deploy.service"), check=False
                ).returncode
                if not RETRY.exists():
                    return code
            print("The deploy service did not take the retry request.", file=sys.stderr)
            return 1
        return run()
    except (DeployError, EvidenceError, OSError, ValueError) as error:
        print(f"Deploy stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
