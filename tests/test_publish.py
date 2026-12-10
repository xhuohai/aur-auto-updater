"""Publication behavior with isolated files and fake SSH/Git service boundaries."""

import base64
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import publish


PUBLIC_KEY = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519" + b"\x00\x00\x00\x20" + b"a" * 32).decode()
TEST_FINGERPRINT = "SHA256:" + base64.b64encode(
    hashlib.sha256(base64.b64decode(PUBLIC_KEY)).digest()).decode().rstrip("=")
PRIVATE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-fixture\n-----END OPENSSH PRIVATE KEY-----"


def package_files(name, version):
    return {
        "PKGBUILD": f"pkgname={name}\npkgver={version}\npkgrel=1\n",
        ".SRCINFO": f"pkgbase = {name}\n\tpkgver = {version}\n\tpkgrel = 1\npkgname = {name}\n",
        "nvchecker_oldver.json": json.dumps({"version": 2, "data": {name: {"version": version}}}),
    }


class GitService:
    """Represent the remote files users can observe after git push."""

    def __init__(self, repository):
        self.repository = repository
        self.aur = {}
        self.github = self.snapshot(repository)
        self.github_head = dict(self.github)
        self.clones = {}
        self.committed = {}
        self.aur_pushes = []
        self.github_pushes = 0
        self.commits = []
        self.fail_aur = set()
        self.fail_github = False
        self.bad_key = False
        self.key_modes = []
        self.authenticated = False
        self.scan = f"aur.archlinux.org ssh-ed25519 {PUBLIC_KEY}\n"

    @staticmethod
    def snapshot(directory):
        return {str(file.relative_to(directory)): file.read_text()
                for file in directory.rglob("*") if file.is_file()}

    def run(self, args, *, cwd=None, env=None, **kwargs):
        if "AUR_SSH_PRIVATE_KEY" in env:
            raise AssertionError("Private key leaked into a child environment")
        cwd = Path(cwd) if cwd else None
        result = subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "ssh-keyscan":
            result.stdout = self.scan
            return result
        if args[0] == "ssh-keygen":
            self.key_modes.append(stat.S_IMODE(Path(args[-1]).stat().st_mode))
            if self.bad_key:
                result.returncode = 1
                result.stderr = PRIVATE_KEY
            else:
                self.authenticated = True
            return result
        if args[0] != "git":
            raise AssertionError(f"Unexpected external service {args[0]}")
        if not self.authenticated:
            raise AssertionError("Git used before the SSH boundary accepted the host and key")
        arguments = args[1:]
        while arguments and arguments[0] == "-c":
            arguments = arguments[2:]
        operation = arguments[0]
        if operation == "clone":
            destination = Path(arguments[-1])
            name = arguments[-2].rsplit("/", 1)[-1].removesuffix(".git")
            destination.mkdir()
            for file, content in self.aur.get(name, {}).items():
                (destination / file).write_text(content)
            self.clones[destination] = name
            self.committed[destination] = dict(self.aur.get(name, {}))
        elif operation == "add":
            pass
        elif operation == "diff":
            paths = arguments[arguments.index("--") + 1:]
            previous = self.github_head if cwd == self.repository else self.committed[cwd]
            result.returncode = int(any(previous.get(file) != (cwd / file).read_text()
                                        for file in paths))
        elif operation == "commit":
            self.commits.append(cwd)
            self.committed[cwd] = self.snapshot(cwd)
            if cwd == self.repository:
                self.github_head = dict(self.committed[cwd])
        elif operation == "push":
            if cwd == self.repository:
                if self.fail_github:
                    result.returncode = 1
                else:
                    self.github = dict(self.github_head)
                    self.github_pushes += 1
            else:
                name = self.clones[cwd]
                if name in self.fail_aur:
                    result.returncode = 1
                    result.stderr = f"remote rejected {PRIVATE_KEY}"
                else:
                    self.aur[name] = dict(self.committed[cwd])
                    self.aur_pushes.append(name)
        elif operation == "symbolic-ref":
            result.stdout = "main\n"
        elif operation == "rev-list":
            result.stdout = "0\n" if self.github_head == self.github else "1\n"
        elif operation in ("fetch", "rebase", "show-ref"):
            pass
        else:
            raise AssertionError(f"Unexpected Git operation {operation}")
        return result


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repository = self.base / "repository"
        self.repository.mkdir()
        self.results = self.base / "results"
        self.summary = self.base / "summary.md"
        self.add_package("alpha-bin", "1.0", "2.0")
        self.service = GitService(self.repository)

    def add_package(self, name, old, new):
        known = self.repository / "packages" / name
        known.mkdir(parents=True)
        for file, content in package_files(name, old).items():
            (known / file).write_text(content)
        (known / "nvchecker.toml").write_text(f'[{name}]\nsource = "manual"\n')
        if new is not None:
            artifact = self.results / "packages" / name
            artifact.mkdir(parents=True)
            for file, content in package_files(name, new).items():
                (artifact / file).write_text(content)

    def invoke(self, *, production=False, private_key=PRIVATE_KEY, fingerprint=TEST_FINGERPRINT):
        output = io.StringIO()
        environment = {"GITHUB_STEP_SUMMARY": str(self.summary)}
        if private_key is not None:
            environment["AUR_SSH_PRIVATE_KEY"] = private_key
        arguments = [str(self.results)] + (["--publish"] if production else [])
        with (patch.object(publish, "ROOT", self.repository),
              patch.object(publish, "AUR_FINGERPRINT", fingerprint),
              patch.dict(os.environ, environment, clear=True),
              patch.object(publish.subprocess, "run", side_effect=self.service.run),
              redirect_stdout(output)):
            status = publish.main(arguments)
        return status, output.getvalue()

    def version(self, name):
        state = json.loads((self.repository / "packages" / name / "nvchecker_oldver.json").read_text())
        return state["data"][name]["version"]

    def test_preview_needs_no_key_and_changes_neither_repository_nor_aur(self):
        before = self.service.snapshot(self.repository)
        status, output = self.invoke(private_key=None)
        self.assertEqual(status, 0)
        self.assertIn("alpha-bin 2.0-1", output)
        self.assertIn("preview only", self.summary.read_text())
        self.assertEqual(self.service.snapshot(self.repository), before)
        self.assertEqual(self.service.aur, {})
        self.assertFalse(self.service.authenticated)
        self.assertEqual(self.service.commits, [])

    def test_no_artifacts_is_green_in_preview_and_publish_without_a_key(self):
        shutil.rmtree(self.results)
        for production in (False, True):
            with self.subTest(production=production):
                status, output = self.invoke(production=production, private_key=None)
                self.assertEqual(status, 0)
                self.assertIn("No successful build artifacts", output)
                self.assertFalse(self.service.authenticated)
                self.assertEqual(self.version("alpha-bin"), "1.0")

    def test_success_advances_state_after_aur_and_saves_one_github_commit(self):
        self.add_package("beta-bin", "3.0", "4.0")
        self.service.github = self.service.snapshot(self.repository)
        status, output = self.invoke(production=True)
        self.assertEqual(status, 0)
        self.assertEqual(self.version("alpha-bin"), "2.0")
        self.assertEqual(self.version("beta-bin"), "4.0")
        self.assertEqual(set(self.service.aur), {"alpha-bin", "beta-bin"})
        self.assertEqual(set(self.service.aur["alpha-bin"]), {"PKGBUILD", ".SRCINFO"})
        self.assertEqual(self.service.github_pushes, 1)
        self.assertEqual(self.service.commits.count(self.repository), 1)
        self.assertEqual(self.service.github, self.service.snapshot(self.repository))
        self.assertEqual(self.service.key_modes, [0o600])
        self.assertIn("Successful package states saved", output)

    def test_one_failure_does_not_advance_it_or_block_other_packages(self):
        self.add_package("beta-bin", "3.0", "4.0")
        self.service.github = self.service.snapshot(self.repository)
        self.service.fail_aur.add("alpha-bin")
        status, output = self.invoke(production=True)
        self.assertEqual(status, 1)
        self.assertEqual(self.version("alpha-bin"), "1.0")
        self.assertEqual(self.version("beta-bin"), "4.0")
        self.assertNotIn("alpha-bin", self.service.aur)
        self.assertIn("beta-bin", self.service.aur)
        self.assertEqual(self.service.github_pushes, 1)
        github_alpha = json.loads(self.service.github["packages/alpha-bin/nvchecker_oldver.json"])
        self.assertEqual(github_alpha["data"]["alpha-bin"]["version"], "1.0")
        self.assertNotIn(PRIVATE_KEY, output)
        self.assertNotIn(PRIVATE_KEY, self.summary.read_text())

    def test_second_run_is_a_noop_without_more_commits_or_pushes(self):
        self.assertEqual(self.invoke(production=True)[0], 0)
        commits = list(self.service.commits)
        self.assertEqual(self.invoke(production=True)[0], 0)
        self.assertEqual(self.service.commits, commits)
        self.assertEqual(self.service.aur_pushes, ["alpha-bin"])
        self.assertEqual(self.service.github_pushes, 1)
        self.assertEqual(self.version("alpha-bin"), "2.0")

    def test_already_published_aur_recovers_a_missing_github_state(self):
        self.service.aur["alpha-bin"] = {
            file: content for file, content in package_files("alpha-bin", "2.0").items()
            if file != "nvchecker_oldver.json"
        }
        status, _ = self.invoke(production=True)
        self.assertEqual(status, 0)
        self.assertEqual(self.service.aur_pushes, [])
        self.assertEqual(self.version("alpha-bin"), "2.0")
        self.assertEqual(self.service.github_pushes, 1)

    def test_missing_or_invalid_credential_does_not_advance_state(self):
        for key in (None, "", "not-a-key"):
            with self.subTest(key=key):
                self.service.bad_key = True
                status, output = self.invoke(production=True, private_key=key)
                self.assertEqual(status, 1)
                self.assertEqual(self.version("alpha-bin"), "1.0")
                self.assertEqual(self.service.aur, {})
                self.assertEqual(self.service.github_pushes, 0)
                self.assertNotIn(PRIVATE_KEY, output)

    def test_host_fingerprint_rejection_happens_before_authentication(self):
        status, output = self.invoke(production=True, fingerprint=publish.AUR_FINGERPRINT)
        self.assertEqual(status, 1)
        self.assertIn("fingerprint", output)
        self.assertFalse(self.service.authenticated)
        self.assertEqual(self.service.key_modes, [])
        self.assertEqual(self.version("alpha-bin"), "1.0")
        self.assertEqual(self.service.aur, {})
        self.assertNotIn(PRIVATE_KEY, output)

    def test_missing_hostkey_and_unexpected_host_are_rejected(self):
        for scan in ("", f"attacker.example ssh-ed25519 {PUBLIC_KEY}\n"):
            with self.subTest(scan=scan):
                self.service.scan = scan
                status, _ = self.invoke(production=True)
                self.assertEqual(status, 1)
                self.assertFalse(self.service.authenticated)
                self.assertEqual(self.version("alpha-bin"), "1.0")

    def test_incomplete_artifact_does_not_block_an_independent_success(self):
        self.add_package("beta-bin", "3.0", "4.0")
        self.service.github = self.service.snapshot(self.repository)
        (self.results / "packages/beta-bin/.SRCINFO").unlink()
        status, output = self.invoke(production=True)
        self.assertEqual(status, 1)
        self.assertIn("beta-bin: invalid artifact", output)
        self.assertEqual(self.version("alpha-bin"), "2.0")
        self.assertEqual(self.version("beta-bin"), "3.0")
        self.assertEqual(self.service.github_pushes, 1)

    def test_unknown_or_symlinked_artifacts_cannot_escape_known_packages(self):
        artifact = self.results / "packages/alpha-bin"
        artifact.rename(artifact.with_name("unknown-bin"))
        status, output = self.invoke(production=True)
        self.assertEqual(status, 1)
        self.assertIn("unknown package", output)
        self.assertFalse(self.service.authenticated)
        shutil.rmtree(artifact.with_name("unknown-bin"))
        artifact.symlink_to(self.repository / "packages/alpha-bin", target_is_directory=True)
        status, output = self.invoke(production=True)
        self.assertEqual(status, 1)
        self.assertIn("symlink", output)
        self.assertEqual(self.version("alpha-bin"), "1.0")

    def test_wrong_version_is_not_published(self):
        state = self.results / "packages/alpha-bin/nvchecker_oldver.json"
        state.write_text(package_files("alpha-bin", "9.0")["nvchecker_oldver.json"])
        status, output = self.invoke(production=True)
        self.assertEqual(status, 1)
        self.assertIn("version does not match", output)
        self.assertEqual(self.version("alpha-bin"), "1.0")
        self.assertFalse(self.service.authenticated)

    def test_github_failure_reports_reconciliation_without_rolling_back_aur(self):
        self.service.fail_github = True
        status, output = self.invoke(production=True)
        self.assertEqual(status, 1)
        self.assertIn("rerun to reconcile", output)
        self.assertIn("alpha-bin", self.service.aur)
        github_state = json.loads(self.service.github["packages/alpha-bin/nvchecker_oldver.json"])
        self.assertEqual(github_state["data"]["alpha-bin"]["version"], "1.0")
        self.service.fail_github = False
        status, _ = self.invoke(production=True)
        self.assertEqual(status, 0)
        self.assertEqual(self.service.github_pushes, 1)
        self.assertEqual(self.service.aur_pushes, ["alpha-bin"])
        self.assertEqual(self.service.commits.count(self.repository), 1)
        self.assertEqual(self.service.github, self.service.snapshot(self.repository))


if __name__ == "__main__":
    unittest.main()
