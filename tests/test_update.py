import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update.py"
SPEC = importlib.util.spec_from_file_location("aur_update", SCRIPT)
update = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = update
SPEC.loader.exec_module(update)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repository"
        self.packages = self.repo / "packages"
        self.packages.mkdir(parents=True)
        self.package = self.create_package("example-bin")
        self.other = self.create_package("another-bin", version="9.0")
        self.output = self.root / "check.json"
        self.artifacts = self.root / "artifacts"
        self.github_output = self.root / "github-output"
        self.config = self.root / "makepkg.conf"
        self.config.write_text("CARCH=x86_64\n", encoding="utf-8")
        self.root_patch = mock.patch.object(update, "ROOT", self.repo)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.config_patch = mock.patch.object(update, "MAKEPKG_CONFIG", self.config)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.environment = mock.patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.uid_patch = mock.patch.object(update.os, "geteuid", return_value=1000)
        self.uid_patch.start()
        self.addCleanup(self.uid_patch.stop)
        self.arch_patch = mock.patch.object(update.platform, "machine", return_value="x86_64")
        self.arch_patch.start()
        self.addCleanup(self.arch_patch.stop)
        self.original = self.snapshot(self.repo)

    def create_package(self, name, version="1.0"):
        package = self.packages / name
        package.mkdir()
        (package / "PKGBUILD").write_text(
            f'pkgname="{name}"\npkgver="{version}"\npkgrel=7\n'
            'arch=("x86_64" "aarch64")\n'
            'source_x86_64=("native.deb")\nsource_aarch64=("arm.deb")\n'
            "sha256sums_x86_64=('old-native')\nsha256sums_aarch64=('old-arm')\n",
            encoding="utf-8",
        )
        (package / ".SRCINFO").write_text(
            f"pkgbase = {name}\n\tpkgver = {version}\n\tpkgrel = 7\n"
            "\tarch = x86_64\n\tarch = aarch64\n", encoding="utf-8",
        )
        (package / "nvchecker.toml").write_text(
            '[__config__]\noldver = "nvchecker_oldver.json"\n'
            'newver = "nvchecker_newver.json"\nkeyfile = "missing-token.toml"\n'
            f'\n[{name}]\nsource = "github"\ngithub = "owner/repo"\n', encoding="utf-8",
        )
        (package / "nvchecker_oldver.json").write_text(
            json.dumps(self.version_state(name, version)), encoding="utf-8",
        )
        (package / "patches").mkdir()
        (package / "patches" / "fix.patch").write_text("recipe attachment\n", encoding="utf-8")
        return package

    @staticmethod
    def version_state(package="example-bin", version="2.0"):
        return {"version": 2, "data": {package: {"version": version, "url": "https://example.org/release"}}}

    @staticmethod
    def snapshot(path):
        return {str(item.relative_to(path)): item.read_bytes()
                for item in path.rglob("*") if item.is_file()}

    def invoke(self, *arguments):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = update.main(list(arguments))
        return status, stdout.getvalue(), stderr.getvalue()

    def nvchecker(self, version="2.0", result=None, failure=False, seen=None):
        state = result if result is not None else self.version_state(version=version)

        def execute(command, *, cwd, check):
            self.assertEqual(command[0], "nvchecker")
            self.assertIn("--failures", command)
            self.assertTrue(check)
            config = Path(command[command.index("-c") + 1])
            values = tomllib.loads(config.read_text(encoding="utf-8"))
            settings = values["__config__"]
            self.assertNotEqual(Path(cwd), self.package)
            self.assertEqual(Path(settings["oldver"]).parent, Path(cwd))
            self.assertEqual(json.loads(Path(settings["oldver"]).read_text()), self.version_state(version="1.0"))
            if os.environ.get("GH_TOKEN"):
                keyfile = Path(settings["keyfile"])
                self.assertEqual(tomllib.loads(keyfile.read_text())["keys"]["github"], os.environ["GH_TOKEN"])
                self.assertEqual(keyfile.stat().st_mode & 0o777, 0o600)
                if seen is not None:
                    seen.append(keyfile)
            else:
                self.assertNotIn("keyfile", settings)
            Path(settings["newver"]).write_text(json.dumps(state), encoding="utf-8")
            if failure:
                raise subprocess.CalledProcessError(3, command)
            return subprocess.CompletedProcess(command, 0)

        return execute

    def write_check(self, *, package="example-bin", version="2.0", changed=True):
        value = {"package": package, "version": version, "changed": changed,
                 "newver": self.version_state(package, version)}
        self.output.write_text(json.dumps(value), encoding="utf-8")
        return value

    def builder(self, *, fail_at=None, events=None, scratches=None):
        events = events if events is not None else []
        caches = set()

        def execute(command, *, cwd, env, check, text=False, stdout=None):
            work = Path(cwd)
            self.assertNotEqual(work, self.package)
            self.assertEqual((work / "patches" / "fix.patch").read_text(), "recipe attachment\n")
            self.assertNotIn("CARCH", env)
            self.assertNotIn("GH_TOKEN", env)
            config = Path(env["MAKEPKG_CONF"])
            configuration = config.read_text(encoding="utf-8")
            architecture = re.search(r"(?m)^CARCH=(\w+)$", configuration)[1]
            caches.add(env["SRCDEST"])
            self.assertEqual(len(caches), 1)
            self.assertTrue(Path(env["SRCDEST"]).is_dir())
            if scratches is not None:
                scratches.append(work)
            if command[0] == "updpkgsums":
                events.append(("checksums", architecture))
                recipe = (work / "PKGBUILD").read_text()
                (work / "PKGBUILD").write_text(recipe.replace("old-native", "new-native").replace("old-arm", "new-arm"))
                (Path(env["SRCDEST"]) / "native.deb").write_bytes(b"downloaded-native")
                (Path(env["SRCDEST"]) / "arm.deb").write_bytes(b"downloaded-arm")
                operation = "checksums"
            elif "--printsrcinfo" in command:
                recipe = (work / "PKGBUILD").read_text()
                version = re.search(r'(?m)^pkgver=["\']?([^"\'\n]+)', recipe)[1]
                release = re.search(r"(?m)^pkgrel=(\d+)", recipe)[1]
                events.append(("metadata", architecture))
                return subprocess.CompletedProcess(command, 0,
                    f"pkgbase = example-bin\n\tpkgver = {version}\n\tpkgrel = {release}\n"
                    "\tarch = x86_64\n\tarch = aarch64\n"
                    "\tsource_x86_64 = native.deb\n\tsource_aarch64 = arm.deb\n"
                    "\tsha256sums_x86_64 = new-native\n\tsha256sums_aarch64 = new-arm\n"
                    "\npkgname = example-bin\n")
            elif "--verifysource" in command:
                operation = "verify-" + architecture
                events.append(("verify", architecture))
                self.assertEqual((Path(env["SRCDEST"]) / "native.deb").read_bytes(), b"downloaded-native")
                self.assertEqual((Path(env["SRCDEST"]) / "arm.deb").read_bytes(), b"downloaded-arm")
            else:
                operation = "build"
                events.append(("build", architecture))
                self.assertEqual(architecture, "x86_64")
                for flag in ("--syncdeps", "--noconfirm", "--cleanbuild", "--clean"):
                    self.assertIn(flag, command)
            if fail_at == operation:
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0)

        return execute

    def test_plan_discovers_complete_packages_and_selects_one(self):
        incomplete = self.packages / "incomplete-bin"
        incomplete.mkdir()
        (incomplete / "PKGBUILD").write_text("pkgver=1\n")
        status, stdout, stderr = self.invoke("plan")
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout), {"package": ["another-bin", "example-bin"]})
        status, stdout, stderr = self.invoke("plan", "--package", "example-bin")
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout), {"package": ["example-bin"]})

    def test_unknown_package_is_rejected_for_every_command(self):
        for arguments in (("plan", "--package", "../outside"),
                          ("check", "missing-bin", "--output", str(self.output)),
                          ("build", "missing-bin", "--check", str(self.output), "--output", str(self.artifacts))):
            with self.subTest(arguments=arguments), mock.patch.object(update.subprocess, "run") as execute:
                status, stdout, stderr = self.invoke(*arguments)
                self.assertEqual(status, 1)
                self.assertIn("Unknown package", stderr)
                execute.assert_not_called()
                self.assertEqual(stdout, "")

    def test_check_unchanged_changed_and_forced_do_not_advance_state(self):
        os.environ["GITHUB_OUTPUT"] = str(self.github_output)
        for version, force, changed, build in (("1.0", False, False, "false"),
                                               ("2.0", False, True, "true"),
                                               ("1.0", True, False, "true")):
            with self.subTest(version=version, force=force), mock.patch.object(
                    update.subprocess, "run", side_effect=self.nvchecker(version)):
                arguments = ["check", "example-bin", "--output", str(self.output)]
                if force:
                    arguments.append("--force")
                status, stdout, stderr = self.invoke(*arguments)
                self.assertEqual(status, 0, stderr)
                self.assertIn(version, stdout)
                self.assertEqual(json.loads(self.output.read_text()), {
                    "package": "example-bin", "version": version, "changed": changed,
                    "newver": self.version_state(version=version),
                })
                self.assertEqual(self.github_output.read_text().splitlines()[-1], "build=" + build)
                self.assertEqual(self.snapshot(self.repo), self.original)

    def test_token_is_temporary_and_check_can_run_twice(self):
        os.environ["GH_TOKEN"] = 'token-with-"-quote'
        seen = []
        for _ in range(2):
            with mock.patch.object(update.subprocess, "run", side_effect=self.nvchecker(seen=seen)):
                status, _, stderr = self.invoke("check", "example-bin", "--output", str(self.output))
            self.assertEqual(status, 0, stderr)
        self.assertTrue(all(not keyfile.exists() for keyfile in seen))
        self.assertNotEqual(seen[0].parent, seen[1].parent)
        self.assertEqual(self.snapshot(self.repo), self.original)

    def test_query_failure_or_missing_result_never_creates_check(self):
        for result, failure in ((self.version_state(), True), ({"version": 2, "data": {}}, False),
                                (self.version_state(version="2.0;touch injected"), False)):
            with self.subTest(result=result, failure=failure), mock.patch.object(
                    update.subprocess, "run", side_effect=self.nvchecker(result=result, failure=failure)):
                status, _, stderr = self.invoke("check", "example-bin", "--output", str(self.output))
                self.assertEqual(status, 1)
                self.assertTrue(stderr)
                self.assertFalse(self.output.exists())
                self.assertFalse(self.github_output.exists())
                self.assertEqual(self.snapshot(self.repo), self.original)

    def test_missing_newver_file_is_a_query_error(self):
        with mock.patch.object(update.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            status, _, stderr = self.invoke("check", "example-bin", "--output", str(self.output))
        self.assertEqual(status, 1)
        self.assertIn("Cannot read JSON", stderr)
        self.assertFalse(self.output.exists())

    def test_build_checks_all_architectures_but_only_builds_native(self):
        record = self.write_check()
        events = []
        scratches = []
        os.environ["CARCH"] = "aarch64"
        os.environ["GH_TOKEN"] = "do-not-pass-to-build"
        with mock.patch.object(update.subprocess, "run", side_effect=self.builder(events=events, scratches=scratches)):
            status, stdout, stderr = self.invoke("build", "example-bin", "--check", str(self.output), "--output", str(self.artifacts))
        self.assertEqual(status, 0, stderr)
        result = self.artifacts / "packages" / "example-bin"
        self.assertEqual({path.name for path in result.iterdir()}, {"PKGBUILD", ".SRCINFO", "nvchecker_oldver.json"})
        recipe = (result / "PKGBUILD").read_text()
        self.assertIn("pkgver=2.0\n", recipe)
        self.assertIn("pkgrel=1\n", recipe)
        self.assertIn("new-arm", recipe)
        self.assertIn("\tpkgver = 2.0\n", (result / ".SRCINFO").read_text())
        self.assertEqual(json.loads((result / "nvchecker_oldver.json").read_text()), record["newver"])
        self.assertEqual([event for event in events if event[0] == "verify"], [("verify", "aarch64"), ("verify", "x86_64")])
        self.assertEqual([event for event in events if event[0] == "build"], [("build", "x86_64")])
        self.assertIn("verifying sources for aarch64", stdout)
        self.assertIn("building native x86_64 package only", stdout)
        self.assertNotIn("aarch64 build", stdout)
        self.assertTrue(all(not path.exists() for path in scratches))
        self.assertFalse((self.artifacts / "packages" / "another-bin").exists())
        self.assertEqual(self.snapshot(self.repo), self.original)

    def test_forced_unchanged_build_preserves_version_and_release_and_is_repeatable(self):
        self.write_check(version="1.0", changed=False)
        previous = None
        for _ in range(2):
            with mock.patch.object(update.subprocess, "run", side_effect=self.builder()):
                status, _, stderr = self.invoke("build", "example-bin", "--check", str(self.output), "--output", str(self.artifacts))
            self.assertEqual(status, 0, stderr)
            result = self.artifacts / "packages" / "example-bin"
            recipe = (result / "PKGBUILD").read_text()
            self.assertIn('pkgver="1.0"\n', recipe)
            self.assertIn("pkgrel=7\n", recipe)
            current = self.snapshot(self.artifacts)
            if previous is not None:
                self.assertEqual(current, previous)
            previous = current
        self.assertEqual(self.snapshot(self.repo), self.original)

    def test_build_failure_does_not_advance_state_or_replace_previous_artifacts(self):
        self.write_check()
        result = self.artifacts / "packages" / "example-bin"
        result.mkdir(parents=True)
        (result / "PKGBUILD").write_text("previous successful result\n")
        previous = self.snapshot(self.artifacts)
        for fail_at in ("checksums", "verify-aarch64", "verify-x86_64", "build"):
            with self.subTest(fail_at=fail_at), mock.patch.object(
                    update.subprocess, "run", side_effect=self.builder(fail_at=fail_at)):
                status, _, stderr = self.invoke("build", "example-bin", "--check", str(self.output), "--output", str(self.artifacts))
                self.assertEqual(status, 1)
                self.assertTrue(stderr)
                self.assertEqual(self.snapshot(self.artifacts), previous)
                self.assertEqual(self.snapshot(self.repo), self.original)
        self.assertEqual({path.name for path in result.parent.iterdir()}, {"example-bin"})

    def test_failed_build_does_not_create_new_artifact_tree(self):
        self.write_check()
        with mock.patch.object(update.subprocess, "run", side_effect=self.builder(fail_at="build")):
            status, _, _ = self.invoke("build", "example-bin", "--check", str(self.output), "--output", str(self.artifacts))
        self.assertEqual(status, 1)
        self.assertFalse(self.artifacts.exists())
        self.assertEqual(self.snapshot(self.repo), self.original)

    def test_build_rejects_mismatched_stale_or_malformed_check_before_commands(self):
        valid = self.write_check()
        mutations = [dict(valid, package="another-bin"), dict(valid, version="2.0; exit 0"),
                     dict(valid, changed="true"), dict(valid, changed=False),
                     dict(valid, version="3.0"), dict(valid, newver={"version": 2, "data": {}})]
        for value in mutations:
            self.output.write_text(json.dumps(value))
            with self.subTest(value=value), mock.patch.object(update.subprocess, "run") as execute:
                status, _, _ = self.invoke("build", "example-bin", "--check", str(self.output), "--output", str(self.artifacts))
                self.assertEqual(status, 1)
                execute.assert_not_called()
                self.assertFalse(self.artifacts.exists())
        self.assertEqual(self.snapshot(self.repo), self.original)

    def test_build_rejects_root_and_repository_output(self):
        self.write_check()
        for root_user, output in ((True, self.artifacts), (False, self.repo)):
            with self.subTest(root_user=root_user), mock.patch.object(update.os, "geteuid", return_value=0 if root_user else 1000), mock.patch.object(update.subprocess, "run") as execute:
                status, _, _ = self.invoke("build", "example-bin", "--check", str(self.output), "--output", str(output))
                self.assertEqual(status, 1)
                execute.assert_not_called()
        self.assertEqual(self.snapshot(self.repo), self.original)

    def test_check_cannot_overwrite_repository_package_files(self):
        with mock.patch.object(update.subprocess, "run") as execute:
            status, _, _ = self.invoke("check", "example-bin", "--output", str(self.package / "nvchecker_oldver.json"))
        self.assertEqual(status, 1)
        execute.assert_not_called()
        self.assertEqual(self.snapshot(self.repo), self.original)

    def test_verification_override_really_selects_arch_after_system_config(self):
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            config = update.makepkg_config(Path(temporary), "aarch64", {})
            completed = subprocess.run(["bash", "-c", 'source "$1"; printf "%s" "$CARCH"', "bash", str(config)],
                                       check=True, capture_output=True, text=True)
        self.assertEqual(completed.stdout, "aarch64")


if __name__ == "__main__":
    unittest.main()
