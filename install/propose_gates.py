"""Open an installation PR for a reviewed repository gate workflow."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from .install_common import InstallError


def run(repo: Path, *args: str) -> str:
    environment = os.environ.copy()
    for name in ("GH_REPO", "GH_HOST", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        environment.pop(name, None)
    return subprocess.check_output(args, cwd=repo, env=environment, text=True).strip()


def propose(repo: Path, workflow: Path, app_helper: Path | None) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}\.ya?ml", workflow.name):
        raise InstallError("Choose a workflow file with a GitHub Actions YAML filename.")
    contents = workflow.read_bytes()
    if not contents.strip():
        raise InstallError("The reviewed workflow file is empty.")
    bot = os.environ.get("GH_APP_BOT_LOGIN", "")
    if app_helper and not re.fullmatch(r"[A-Za-z0-9-]+\[bot\]", bot):
        raise InstallError("Set GH_APP_BOT_LOGIN to the approved publishing App bot.")

    prefix = ("uv", "run", "--no-project", str(app_helper), "--") if app_helper else ()

    def remote(directory: Path, *args: str) -> str:
        return run(directory, *prefix, *args)

    origin = run(repo, "git", "config", "--get", "remote.origin.url")
    target_repo = re.fullmatch(
        r"(?:https://|ssh://git@|git@)([A-Za-z0-9.-]+)[/:]"
        r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?",
        origin,
    )
    if not target_repo:
        raise InstallError("Use a GitHub HTTPS or SSH URL for the origin remote.")
    target_name = "/".join(target_repo.groups())
    digest = hashlib.sha256(contents).hexdigest()[:12]
    branch = f"engsys/install-{workflow.stem}-{digest}"
    existing = remote(
        repo,
        "gh",
        "pr",
        "list",
        "--head",
        branch,
        "--repo",
        target_name,
        "--state",
        "open",
        "--json",
        "url",
        "--jq",
        ".[0].url // empty",
    )
    if existing:
        return existing
    base = remote(
        repo,
        "gh",
        "repo",
        "view",
        target_name,
        "--json",
        "defaultBranchRef",
        "--jq",
        ".defaultBranchRef.name",
    )
    ref = f"refs/heads/{base}"
    run(repo, "git", "check-ref-format", ref)
    tracking = f"refs/remotes/origin/{base}"
    remote(
        repo, "git", "fetch", "--no-tags", "--no-write-fetch-head", "origin", f"{ref}:{tracking}"
    )
    source = run(repo, "git", "rev-parse", "--verify", f"{tracking}^{{commit}}")
    commit_identity: tuple[str, ...] = ()
    if app_helper:
        actor_id = remote(repo, "gh", "api", f"users/{quote(bot, safe='')}", "--jq", ".id")
        if not actor_id.isdecimal():
            raise InstallError("GitHub did not return a bot account ID.")
        email = f"{actor_id}+{bot}@users.noreply.github.com"
        commit_identity = ("-c", f"user.name={bot}", "-c", f"user.email={email}")
    relative = Path(".github/workflows") / workflow.name
    with TemporaryDirectory(prefix="engsys-gates-") as staging:
        checkout = Path(staging) / "checkout"
        run(repo, "git", "worktree", "add", "--detach", str(checkout), source)
        try:
            for directory in (checkout / ".github", checkout / relative.parent):
                if directory.is_symlink():
                    raise InstallError("The target workflow directory must not be a symlink.")
                directory.mkdir(exist_ok=True)
            target = checkout / relative
            if target.is_symlink():
                raise InstallError("The target workflow must not be a symlink.")
            if target.is_file() and target.read_bytes() == contents:
                return f"{relative} is already installed on {base}."
            target.write_bytes(contents)
            run(checkout, "git", "add", "--", relative.as_posix())
            date = run(checkout, "git", "show", "-s", "--format=%cI", source)
            run(
                checkout,
                "env",
                f"GIT_AUTHOR_DATE={date}",
                f"GIT_COMMITTER_DATE={date}",
                "git",
                *commit_identity,
                "commit",
                "-m",
                "Install engsys quality gates",
            )
            if run(checkout, "git", "diff", "--name-only", source, "HEAD") != relative.as_posix():
                raise InstallError("The gate installation commit must change only the workflow.")
            body = Path(staging) / "pull-request.md"
            body.write_text(
                "Install the reviewed workflow for unit tests, coverage, and mutation testing.\n\n"
                "Verify the three results on an approved runner before enabling required status "
                "checks in the target branch ruleset.\n",
                encoding="utf-8",
            )
            remote(checkout, "git", "push", "origin", f"HEAD:refs/heads/{branch}")
            return remote(
                checkout,
                "gh",
                "pr",
                "create",
                "--base",
                base,
                "--head",
                branch,
                "--repo",
                target_name,
                "--title",
                "Install engsys quality gates",
                "--body-file",
                str(body),
            )
        finally:
            run(repo, "git", "worktree", "remove", "--force", str(checkout))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--workflow", required=True, type=Path)
    parser.add_argument("--github-app-run", type=Path)
    args = parser.parse_args(argv)
    try:
        helper = args.github_app_run.resolve() if args.github_app_run else None
        print(propose(args.repo.resolve(), args.workflow.resolve(), helper))
    except (OSError, subprocess.CalledProcessError, InstallError) as error:
        print(f"Gate installation PR stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
