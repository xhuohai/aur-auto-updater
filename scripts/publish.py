#!/usr/bin/env python3
"""Preview verified build artifacts, or publish them from the finalizer job."""

from __future__ import annotations

import argparse
import base64
import binascii
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
ARTIFACT_FILES = ("PKGBUILD", ".SRCINFO", "nvchecker_oldver.json")
PACKAGE_FILES = (*ARTIFACT_FILES, "nvchecker.toml")
AUR_HOST = "aur.archlinux.org"
# https://archlinux.org/news/aur-migration-new-ssh-hostkeys/
AUR_FINGERPRINT = "SHA256:RFzBCUItH9LZS0cKB5UE6ceAYhBD5C8GeOBip8Z11+4"
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


class PublishError(Exception):
    """A publication boundary failed without exposing command output or secrets."""


@dataclass(frozen=True)
class Artifact:
    package: str
    directory: Path
    version: str


def command(args: list[str], *, cwd: Path | None = None,
            env: dict[str, str] | None = None,
            allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    process_env = dict(os.environ if env is None else env)
    process_env.pop("AUR_SSH_PRIVATE_KEY", None)
    process_env["GIT_TERMINAL_PROMPT"] = "0"
    if args[0] == "git":
        process_env.setdefault("GIT_AUTHOR_NAME", BOT_NAME)
        process_env.setdefault("GIT_AUTHOR_EMAIL", BOT_EMAIL)
        process_env.setdefault("GIT_COMMITTER_NAME", BOT_NAME)
        process_env.setdefault("GIT_COMMITTER_EMAIL", BOT_EMAIL)
    try:
        result = subprocess.run(args, cwd=cwd, env=process_env, text=True,
                                capture_output=True, check=False)
    except OSError as error:
        raise PublishError(f"Could not execute {args[0]}") from error
    if result.returncode not in allowed:
        # External stderr can contain URLs, credentials, or private key material.
        raise PublishError(f"{args[0]} {args[1]} failed (exit {result.returncode})")
    return result


def load_artifacts(root: Path, repository: Path) -> tuple[list[Artifact], list[str]]:
    artifacts = []
    errors = []
    packages = root / "packages"
    if not root.exists():
        return artifacts, errors
    if root.is_symlink() or not root.is_dir():
        return artifacts, ["Artifact root must be a directory, not a symlink"]
    if not packages.exists():
        if any(root.iterdir()):
            errors.append("Artifact root is missing its packages directory")
        return artifacts, errors
    if packages.is_symlink() or not packages.is_dir():
        return artifacts, ["Artifact packages must be a directory, not a symlink"]
    for directory in sorted(packages.iterdir()):
        name = directory.name
        try:
            if not re.fullmatch(r"[a-z0-9][a-z0-9+_.-]*", name):
                raise ValueError("invalid package name")
            known = repository / "packages" / name
            if (known.is_symlink() or not known.is_dir()
                    or not all((known / file).is_file() for file in PACKAGE_FILES)):
                raise ValueError("unknown package or incomplete repository package")
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("artifact package must be a directory, not a symlink")
            if not all((directory / file).is_file() and not (directory / file).is_symlink()
                       for file in ARTIFACT_FILES):
                raise ValueError("missing artifact file or symlinked artifact")
            fields = {}
            for line in (directory / ".SRCINFO").read_text().splitlines():
                key, separator, value = line.strip().partition(" = ")
                if separator and key in ("pkgbase", "pkgver", "pkgrel"):
                    if key in fields:
                        raise ValueError(f"duplicate {key} in .SRCINFO")
                    fields[key] = value
            if fields.get("pkgbase") != name:
                raise ValueError(".SRCINFO pkgbase does not match artifact package")
            if not fields.get("pkgver") or not fields.get("pkgrel"):
                raise ValueError(".SRCINFO is missing pkgver or pkgrel")
            state = json.loads((directory / "nvchecker_oldver.json").read_text())
            version = state["data"][name]["version"]
            if not isinstance(version, str) or version != fields["pkgver"]:
                raise ValueError("nvchecker version does not match .SRCINFO")
            artifacts.append(Artifact(name, directory, f"{version}-{fields['pkgrel']}"))
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append(f"{name}: invalid artifact ({error})")
    return artifacts, errors


def prepare_ssh(directory: Path, private_key: str) -> dict[str, str]:
    if not private_key.strip():
        raise PublishError("AUR_SSH_PRIVATE_KEY is required for publication")
    scan = command(["ssh-keyscan", "-T", "10", "-t", "ed25519", AUR_HOST]).stdout
    trusted = []
    for line in scan.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) != 3 or fields[:2] != [AUR_HOST, "ssh-ed25519"]:
            raise PublishError("AUR SSH host key scan returned an unexpected host or key type")
        try:
            blob = base64.b64decode(fields[2], validate=True)
        except (ValueError, binascii.Error) as error:
            raise PublishError("AUR SSH host key is malformed") from error
        fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
        if fingerprint != AUR_FINGERPRINT:
            raise PublishError("AUR SSH host fingerprint does not match the official fingerprint")
        trusted.append(line)
    if not trusted:
        raise PublishError("AUR SSH host key scan returned no verified key")
    known_hosts = directory / "known_hosts"
    known_hosts.write_text("\n".join(trusted) + "\n")
    key = directory / "id_ed25519"
    descriptor = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(private_key.rstrip() + "\n")
    command(["ssh-keygen", "-y", "-P", "", "-f", str(key)])
    ssh = ["ssh", "-F", "/dev/null", "-i", str(key),
           "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
           "-o", "BatchMode=yes", "-o", "PasswordAuthentication=no",
           "-o", "KbdInteractiveAuthentication=no", "-o", "StrictHostKeyChecking=yes",
           "-o", f"UserKnownHostsFile={known_hosts}",
           "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=15"]
    return {
        **os.environ,
        "GIT_SSH_COMMAND": shlex.join(ssh),
        "GIT_AUTHOR_NAME": "huochenghai",
        "GIT_AUTHOR_EMAIL": "huochenghai@gmail.com",
        "GIT_COMMITTER_NAME": "huochenghai",
        "GIT_COMMITTER_EMAIL": "huochenghai@gmail.com",
    }


def git_commit(directory: Path, paths: list[str], message: str,
               env: dict[str, str] | None = None) -> bool:
    command(["git", "add", "--", *paths], cwd=directory, env=env)
    difference = command(["git", "diff", "--cached", "--quiet", "--", *paths],
                         cwd=directory, env=env, allowed=(0, 1))
    if difference.returncode == 0:
        return False
    command(["git", "commit", "--quiet", "-m", message, "--only", "--", *paths],
            cwd=directory, env=env)
    return True


def publish_aur(artifact: Artifact, directory: Path, env: dict[str, str]) -> None:
    checkout = directory / artifact.package
    command(["git", "-c", "init.defaultBranch=master", "clone", "--quiet", "--",
             f"ssh://aur@{AUR_HOST}/{artifact.package}.git", str(checkout)], env=env)
    for file in ("PKGBUILD", ".SRCINFO"):
        shutil.copyfile(artifact.directory / file, checkout / file)
    if not git_commit(checkout, ["PKGBUILD", ".SRCINFO"],
                      f"Update {artifact.package} to {artifact.version}", env):
        return
    command(["git", "fetch", "origin"], cwd=checkout, env=env)
    remote = command(["git", "show-ref", "--verify", "--quiet", "refs/remotes/origin/master"],
                     cwd=checkout, env=env, allowed=(0, 1))
    if remote.returncode == 0:
        command(["git", "rebase", "origin/master"], cwd=checkout, env=env)
    command(["git", "push", "origin", "HEAD:refs/heads/master"], cwd=checkout, env=env)


def persist_successes(repository: Path, artifacts: list[Artifact]) -> None:
    paths = [f"packages/{artifact.package}/{file}"
             for artifact in artifacts for file in ARTIFACT_FILES]
    git_commit(repository, paths, "Update verified AUR packages [skip ci]")
    branch = command(["git", "symbolic-ref", "--short", "HEAD"], cwd=repository).stdout.strip()
    if not branch:
        raise PublishError("GitHub checkout must be on a branch")
    command(["git", "fetch", "origin", branch], cwd=repository)
    command(["git", "rebase", f"origin/{branch}"], cwd=repository)
    ahead = command(["git", "rev-list", "--count", f"origin/{branch}..HEAD"],
                    cwd=repository).stdout.strip()
    if ahead == "0":
        return
    command(["git", "push", "origin", f"HEAD:refs/heads/{branch}"], cwd=repository)


def summary(lines: list[str]) -> None:
    text = "\n".join(lines) + "\n"
    print(text, end="")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a") as stream:
            stream.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_root", type=Path)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    artifacts, errors = load_artifacts(args.artifact_root, ROOT)
    lines = ["## AUR publication" if args.publish else "## AUR preview"]
    successes = []
    if not artifacts:
        lines.append("No successful build artifacts. No package or version state changed.")
    elif not args.publish:
        lines.extend(f"- {artifact.package} {artifact.version}: verified build, preview only"
                     for artifact in artifacts)
        lines.append("Publication is disabled. Repository and AUR were not changed.")
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="aur-publish-") as temporary:
                directory = Path(temporary)
                env = prepare_ssh(directory, os.environ.get("AUR_SSH_PRIVATE_KEY", ""))
                for artifact in artifacts:
                    try:
                        publish_aur(artifact, directory, env)
                        for file in ARTIFACT_FILES:
                            shutil.copyfile(artifact.directory / file,
                                            ROOT / "packages" / artifact.package / file)
                        successes.append(artifact)
                        lines.append(f"- {artifact.package} {artifact.version}: published to AUR")
                    except (PublishError, OSError) as error:
                        errors.append(f"{artifact.package}: publication failed ({error})")
                if successes:
                    try:
                        persist_successes(ROOT, successes)
                        lines.append("Successful package states saved to GitHub.")
                    except (PublishError, OSError) as error:
                        errors.append(f"GitHub state persistence failed ({error}); rerun to reconcile AUR successes")
        except (PublishError, OSError) as error:
            errors.append(str(error))
    lines.extend(f"- ERROR: {error}" for error in errors)
    summary(lines)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
