#!/usr/bin/env python3
"""Check upstream versions and build isolated AUR package updates."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib


ROOT = Path(__file__).resolve().parents[1]
MAKEPKG_CONFIG = Path("/etc/makepkg.conf")
REQUIRED_FILES = ("PKGBUILD", ".SRCINFO", "nvchecker.toml", "nvchecker_oldver.json")
RESULT_FILES = ("PKGBUILD", ".SRCINFO", "nvchecker_oldver.json")
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9+_.-]*")
PACKAGE_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+~]*")


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class CheckRecord:
    package: str
    version: str
    changed: bool
    newver: dict

    def as_json(self):
        return {
            "package": self.package,
            "version": self.version,
            "changed": self.changed,
            "newver": self.newver,
        }


def discover_packages():
    packages = ROOT / "packages"
    return {
        path.name: path
        for path in sorted(packages.iterdir())
        if path.is_dir()
        and not path.is_symlink()
        and PACKAGE_NAME.fullmatch(path.name)
        and all((path / name).is_file() for name in REQUIRED_FILES)
    }


def select_package(name):
    packages = discover_packages()
    if name not in packages:
        raise UpdateError(f"Unknown package: {name}")
    return packages[name]


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise UpdateError(f"Cannot read JSON {path}: {error}") from error


def validate_version(value):
    if not isinstance(value, str) or not PACKAGE_VERSION.fullmatch(value):
        raise UpdateError(f"Invalid package version: {value!r}")
    return value


def record_version(record, package):
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 2:
        raise UpdateError("Expected an nvchecker version 2 JSON record")
    data = record.get("data")
    if not isinstance(data, dict) or not isinstance(data.get(package), dict):
        raise UpdateError(f"Missing nvchecker result for {package}")
    return validate_version(data[package].get("version"))


def validate_output(path):
    if path.resolve().is_relative_to((ROOT / "packages").resolve()):
        raise UpdateError("Output must not overwrite repository package files")


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def scratch_config(package_dir, scratch, package):
    text = (package_dir / "nvchecker.toml").read_text(encoding="utf-8")
    config = tomllib.loads(text)
    if not isinstance(config.get(package), dict):
        raise UpdateError(f"Missing nvchecker configuration for {package}")
    lines = text.splitlines(keepends=True)
    start = next((index for index, line in enumerate(lines)
                  if re.fullmatch(r"\s*\[__config__\]\s*(?:#.*)?\n?", line)), None)
    if start is None:
        raise UpdateError("nvchecker.toml must contain [__config__]")
    end = next((index for index in range(start + 1, len(lines))
                if re.match(r"\s*\[", lines[index])), len(lines))
    retained = [line for line in lines[start + 1:end]
                if not re.match(r"\s*(oldver|newver|keyfile)\s*=", line)]
    settings = [
        f"oldver = {json.dumps(str(scratch / 'oldver.json'))}\n",
        f"newver = {json.dumps(str(scratch / 'newver.json'))}\n",
    ]
    token = os.environ.get("GH_TOKEN")
    if token:
        keyfile = scratch / "keyfile.toml"
        keyfile.write_text("[keys]\ngithub = " + json.dumps(token) + "\n", encoding="utf-8")
        keyfile.chmod(0o600)
        settings.append(f"keyfile = {json.dumps(str(keyfile))}\n")
    config_path = scratch / "nvchecker.toml"
    config_path.write_text("".join(lines[:start + 1] + settings + retained + lines[end:]), encoding="utf-8")
    return config_path


def check_package(package, output, force):
    package_dir = select_package(package)
    validate_output(output)
    oldver = read_json(package_dir / "nvchecker_oldver.json")
    old_version = record_version(oldver, package)
    with tempfile.TemporaryDirectory(prefix=f"aur-check-{package}-") as temporary:
        scratch = Path(temporary)
        shutil.copyfile(package_dir / "nvchecker_oldver.json", scratch / "oldver.json")
        config_path = scratch_config(package_dir, scratch, package)
        subprocess.run(["nvchecker", "--failures", "-c", str(config_path), "--entry", package],
                       cwd=scratch, check=True)
        newver = read_json(scratch / "newver.json")
        version = record_version(newver, package)
    record = CheckRecord(package, version, version != old_version, newver)
    write_json(output, record.as_json())
    build = record.changed or force
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            stream.write(f"build={str(build).lower()}\n")
    status = f"{old_version} -> {version}" if record.changed else f"{version} unchanged"
    print(f"{package}: {status}; build={str(build).lower()}")


def read_check(path, package, package_dir):
    value = read_json(path)
    if not isinstance(value, dict) or value.get("package") != package:
        raise UpdateError(f"Check record package must match {package}")
    if type(value.get("changed")) is not bool:
        raise UpdateError("Check record changed must be a boolean")
    version = validate_version(value.get("version"))
    newver = value.get("newver")
    if record_version(newver, package) != version:
        raise UpdateError("Check record version does not match its nvchecker result")
    old_version = record_version(read_json(package_dir / "nvchecker_oldver.json"), package)
    if value["changed"] != (old_version != version):
        raise UpdateError("Check record is stale or has an inconsistent changed flag")
    return CheckRecord(package, version, value["changed"], newver)


def update_recipe(path, version):
    text = path.read_text(encoding="utf-8")
    for key, replacement in (("pkgver", version), ("pkgrel", "1")):
        text, count = re.subn(rf"(?m)^{key}=.*$", f"{key}={replacement}", text)
        if count != 1:
            raise UpdateError(f"PKGBUILD must have exactly one top-level {key} assignment")
    path.write_text(text, encoding="utf-8")


def makepkg_config(scratch, architecture, destinations):
    config = scratch / f"makepkg-{architecture}.conf"
    base = shlex.quote(str(MAKEPKG_CONFIG))
    text = f"source {base}\n"
    text += f"for configuration in {base}.d/*.conf; do\n"
    text += '    if [[ -r "$configuration" ]]; then source "$configuration"; fi\ndone\n'
    text += f"CARCH={shlex.quote(architecture)}\n"
    for name, path in destinations.items():
        text += f"{name}={shlex.quote(str(path))}\n"
    config.write_text(text, encoding="utf-8")
    return config


def source_architectures(srcinfo, package, version, native):
    fields = {}
    for line in srcinfo.splitlines():
        key, separator, value = line.strip().partition(" = ")
        if separator:
            fields.setdefault(key, []).append(value)
    if fields.get("pkgbase") != [package] or fields.get("pkgver") != [version]:
        raise UpdateError("Generated .SRCINFO does not match the checked package/version")
    architectures = fields.get("arch", [])
    architectures += [key.removeprefix("source_") for key in fields if key.startswith("source_")]
    if not architectures:
        raise UpdateError("PKGBUILD declares no architectures")
    if native not in architectures and "any" not in architectures:
        raise UpdateError(f"Package does not support native architecture {native}")
    architectures = set(native if architecture == "any" else architecture for architecture in architectures)
    if any(not re.fullmatch(r"[A-Za-z0-9_]+", architecture) for architecture in architectures):
        raise UpdateError("Invalid source architecture in .SRCINFO")
    return sorted(architectures)


def publish_results(work, record, srcinfo, output):
    destination = output / "packages" / record.package
    validate_output(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{record.package}-", dir=destination.parent) as temporary:
        scratch = Path(temporary)
        result = scratch / "result"
        result.mkdir()
        shutil.copyfile(work / "PKGBUILD", result / "PKGBUILD")
        (result / ".SRCINFO").write_text(srcinfo, encoding="utf-8")
        (result / "nvchecker_oldver.json").write_text(
            json.dumps(record.newver, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        previous = scratch / "previous"
        if destination.exists():
            os.replace(destination, previous)
        try:
            os.replace(result, destination)
        except OSError:
            if previous.exists():
                os.replace(previous, destination)
            raise


def build_package(package, check_path, output):
    package_dir = select_package(package)
    validate_output(output / "packages" / package)
    record = read_check(check_path, package, package_dir)
    if os.geteuid() == 0:
        raise UpdateError("Build must run as an unprivileged user, not root")
    native = platform.machine()
    if not re.fullmatch(r"[A-Za-z0-9_]+", native):
        raise UpdateError(f"Unsupported native architecture: {native}")
    with tempfile.TemporaryDirectory(prefix=f"aur-build-{package}-") as temporary:
        scratch = Path(temporary)
        work = scratch / "package"
        shutil.copytree(package_dir, work)
        if record.changed:
            update_recipe(work / "PKGBUILD", record.version)
        destinations = {name: scratch / directory for name, directory in (
            ("SRCDEST", "sources"), ("PKGDEST", "binaries"), ("SRCPKGDEST", "source-packages"),
            ("LOGDEST", "logs"), ("BUILDDIR", "build"),
        )}
        for directory in destinations.values():
            directory.mkdir()
        env = os.environ.copy()
        env.pop("CARCH", None)
        env.pop("GH_TOKEN", None)
        env.update({name: str(path) for name, path in destinations.items()})
        native_config = makepkg_config(scratch, native, destinations)
        env["MAKEPKG_CONF"] = str(native_config)

        def run_makepkg(*arguments, environment=env, capture=False):
            return subprocess.run(["makepkg", *arguments], cwd=work, env=environment,
                                  check=True, text=True, stdout=subprocess.PIPE if capture else None)

        initial_srcinfo = run_makepkg("--printsrcinfo", capture=True).stdout
        architectures = source_architectures(initial_srcinfo, package, record.version, native)
        subprocess.run(["updpkgsums"], cwd=work, env=env, check=True)
        for architecture in architectures:
            verification_env = env.copy()
            verification_env["MAKEPKG_CONF"] = str(makepkg_config(scratch, architecture, destinations))
            print(f"{package}: verifying sources for {architecture}", flush=True)
            run_makepkg("--verifysource", "--noconfirm", environment=verification_env)
        print(f"{package}: building native {native} package only", flush=True)
        run_makepkg("--syncdeps", "--noconfirm", "--cleanbuild", "--clean")
        srcinfo = run_makepkg("--printsrcinfo", capture=True).stdout
        source_architectures(srcinfo, package, record.version, native)
        publish_results(work, record, srcinfo, output)
    print(f"{package}: {record.version} native build succeeded; results in {output / 'packages' / package}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Print the package build matrix")
    plan.add_argument("--package", default="all")
    check = commands.add_parser("check", help="Check an upstream version without advancing state")
    check.add_argument("package")
    check.add_argument("--output", type=Path, required=True)
    check.add_argument("--force", action="store_true")
    build = commands.add_parser("build", help="Verify sources and build the native package")
    build.add_argument("package")
    build.add_argument("--check", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "plan":
            packages = discover_packages()
            if arguments.package != "all":
                select_package(arguments.package)
                packages = {arguments.package: packages[arguments.package]}
            print(json.dumps({"package": list(packages)}))
        elif arguments.command == "check":
            check_package(arguments.package, arguments.output, arguments.force)
        else:
            build_package(arguments.package, arguments.check, arguments.output)
    except (UpdateError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"update: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
