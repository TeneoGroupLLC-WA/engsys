"""Ask GitHub whether a host runner listener has a job, as a read-only GitHub App.

A listener accepts a job some seconds before any job process starts on the host, so only
GitHub knows that the runner has a job in that window. The upgrade asks before it stops a
listener. The App needs only one permission: read self-hosted runners, on the organization
for a listener in a runner group, or administration read on the repository otherwise. Its
token is requested with that permission alone, expires within an hour, and is never written
to disk.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from engsys.host_config import HostSettings

from .deploy import (
    API,
    API_TIMEOUT_SEC,
    APP_ID,
    KEY_ROOT,
    PATH,
    DeployError,
    check_private,
    encode,
    open_api,
    sign_rs256,
)
from .install_common import InstallError

Opener = Callable[..., object]
Sign = Callable[[Path, bytes], bytes]


@dataclass(frozen=True)
class StatusApp:
    app_id: str
    key_file: Path


def status_app(values: dict[str, str]) -> StatusApp:
    """The listener's runner status App, from its settings."""
    app_id = values.get("ENGSYS_RUNNER_STATUS_APP_ID", "")
    if not APP_ID.fullmatch(app_id):
        raise InstallError(
            "Set ENGSYS_RUNNER_STATUS_APP_ID to the runner status App's ID. An upgrade asks "
            "GitHub whether the listener has a job before it stops the listener."
        )
    key = values.get("ENGSYS_RUNNER_STATUS_APP_KEY_FILE", "")
    if not PATH.fullmatch(key) or ".." in key.split("/") or not key.startswith(f"{KEY_ROOT}/"):
        raise InstallError("Set ENGSYS_RUNNER_STATUS_APP_KEY_FILE to an absolute path under /etc.")
    return StatusApp(app_id, Path(key))


def scope(spec: HostSettings) -> tuple[str, str, dict[str, str]]:
    """The installation lookup, the runner list, and the one permission for a listener."""
    if spec.github_group:
        owner = urllib.parse.quote(spec.owner)
        return (
            f"/orgs/{owner}/installation",
            f"/orgs/{owner}/actions/runners",
            {"organization_self_hosted_runners": "read"},
        )
    repository = "/".join(urllib.parse.quote(part) for part in spec.repository.split("/"))
    return (
        f"/repos/{repository}/installation",
        f"/repos/{repository}/actions/runners",
        {"administration": "read"},
    )


def send(
    opener: Opener, method: str, path: str, bearer: str, payload: object = None
) -> dict[str, object]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(  # noqa: S310 - fixed HTTPS API origin
        API + path,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {bearer}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "engsys-runner-upgrade",
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
    )
    try:
        with opener(request, timeout=API_TIMEOUT_SEC) as response:  # type: ignore[attr-defined]
            answer = json.loads(response.read())
    except urllib.error.HTTPError as error:
        raise InstallError(f"GitHub returned {error.code} for {method} {path}.") from error
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise InstallError(f"GitHub could not be reached for {method} {path}: {error}") from error
    if not isinstance(answer, dict):
        raise InstallError(f"GitHub sent an unexpected answer for {method} {path}.")
    return answer


def busy(
    app: StatusApp,
    spec: HostSettings,
    *,
    opener: Opener = open_api,
    sign: Sign = sign_rs256,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Whether GitHub has given the listener's runner a job. Any doubt counts as busy."""
    try:
        check_private(app.key_file)
        now = int(clock())
        header = encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = {"iat": now - 60, "exp": now + 540, "iss": app.app_id}
        body = encode(json.dumps(claims, separators=(",", ":")).encode())
        signed = f"{header}.{body}".encode("ascii")
        jwt = f"{header}.{body}.{encode(sign(app.key_file, signed))}"
    except (OSError, DeployError) as error:
        raise InstallError(
            "The runner status App's key must be root's, mode 0600, and able to sign."
        ) from error
    installation_path, runners_path, permissions = scope(spec)
    installation = send(opener, "GET", installation_path, jwt).get("id")
    if not isinstance(installation, int) or isinstance(installation, bool) or installation < 1:
        raise InstallError("GitHub sent no usable installation ID for the runner status App.")
    granted = send(
        opener,
        "POST",
        f"/app/installations/{installation}/access_tokens",
        jwt,
        {"permissions": permissions},
    )
    token = granted.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{20,4096}", token):
        raise InstallError("GitHub sent no usable token for the runner status App.")
    query = urllib.parse.urlencode({"name": spec.name})
    found = send(opener, "GET", f"{runners_path}?{query}", token).get("runners")
    if not isinstance(found, list):
        raise InstallError("GitHub sent no runner list.")
    matches = [item for item in found if isinstance(item, dict) and item.get("name") == spec.name]
    if len(matches) != 1:
        raise InstallError(f"GitHub lists {len(matches)} runners named {spec.name}, not one.")
    flag = matches[0].get("busy")
    if not isinstance(flag, bool):
        raise InstallError(f"GitHub sent no busy flag for runner {spec.name}.")
    return flag
