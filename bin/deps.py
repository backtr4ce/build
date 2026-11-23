"""Download and provision pinned dependencies from a JSON manifest."""

from __future__ import annotations

import sys

MIN_PYTHON_VERSION = (3, 14)

if sys.version_info < MIN_PYTHON_VERSION:
    major, minor = MIN_PYTHON_VERSION
    sys.exit(f"Python {major}.{minor} or newer is required.")


import ast
import hashlib
import json
import operator
import os
from argparse import ArgumentParser
from collections.abc import Callable, Container, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from errno import EXDEV
from keyword import iskeyword
from pathlib import Path, PureWindowsPath
from platform import machine
from re import fullmatch
from shutil import copy2, copytree, rmtree
from stat import S_ISLNK, S_IXGRP, S_IXOTH, S_IXUSR
from string import Formatter
from tarfile import TarError, TarFile, TarInfo, data_filter
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import BinaryIO, Literal, NotRequired, Self, TypedDict, cast
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

if os.name == "nt":
    from msvcrt import LK_LOCK, locking
else:
    from fcntl import LOCK_EX, flock


EXIT_FAILURE = 1

CHUNK_SIZE = 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 30
SHA256_HEX_LENGTH = 64
SHA256_HEX_DIGITS = "0123456789abcdef"
TEMP_DIRECTORY_PREFIX = "loader-"

MAX_EXTRACTED_SIZE = 16 * 1024**3  # 16 GiB
MAX_ARCHIVE_MEMBERS = 100_000
ZIP_UNIX_SYSTEM = 3
ZIP_UNIX_MODE_SHIFT = 16
UNIX_EXECUTE_BITS = S_IXUSR | S_IXGRP | S_IXOTH

LOCK_SUFFIX = ".lock"
BACKUP_SUFFIX = ".old"
STATE_RECOVERY_SUFFIX = ".tmp"
LOCK_OFFSET = 0
LOCK_BYTES = 1

type SettingValue = bool | str | int
type ConditionValue = SettingValue | tuple[ConditionValue, ...]
type TarMode = Literal["r:", "r:gz", "r:bz2", "r:xz", "r:zst"]


class Type(Enum):
    FILE = ""
    TAR = ".tar"
    TARGZ = ".tar.gz"
    TARBZ2 = ".tar.bz2"
    TARXZ = ".tar.xz"
    TARZST = ".tar.zst"
    TZST = ".tzst"
    ZIP = ".zip"

    @classmethod
    def from_location(cls, location: str, override: str | None = None) -> Type:
        if override is not None:
            return cls(override)

        path = unquote(urlsplit(location).path).lower()
        for archive_type in sorted(cls, key=lambda item: len(item.value), reverse=True):
            if archive_type is not cls.FILE and path.endswith(archive_type.value):
                return archive_type

        return cls.FILE

    def unarchive(self, source: Path, destination: Path) -> None:
        if self is Type.ZIP:
            self._extract_zip(source, destination)
            return

        if self not in TAR_READ_MODES:
            raise ValueError(f"{self.name} is not an archive")

        self._extract_tar(source, destination, TAR_READ_MODES[self])

    @staticmethod
    def _extract_zip(source: Path, target: Path) -> None:
        with ZipFile(source) as archive:
            members = archive.infolist()

            if (
                len(members) > MAX_ARCHIVE_MEMBERS
                or sum(member.file_size for member in members) > MAX_EXTRACTED_SIZE
            ):
                raise ValueError("ZIP exceeds extraction limits")

            for member in members:
                name = member.orig_filename
                path = PureWindowsPath(name)
                mode = member.external_attr >> ZIP_UNIX_MODE_SHIFT

                if (
                    path.anchor
                    or ".." in path.parts
                    or "\\" in name
                    or "\0" in name
                    or any(
                        ":" in part or part.endswith((" ", ".")) for part in path.parts
                    )
                    or (os.name == "nt" and os.path.isreserved(name))
                    or S_ISLNK(mode)
                ):
                    raise ValueError(f"Unsafe ZIP member: {name!r}")

                output = Path(archive.extract(member, target))
                executable_bits = mode & UNIX_EXECUTE_BITS

                if (
                    member.create_system == ZIP_UNIX_SYSTEM
                    and executable_bits
                    and output.is_file()
                ):
                    output.chmod(output.stat().st_mode | executable_bits)

    @staticmethod
    def _extract_tar(source: Path, target: Path, mode: TarMode) -> None:
        with TarFile.open(source, mode) as archive:

            def limited_members() -> Iterator[TarInfo]:
                total_size = 0

                for count, member in enumerate(archive, 1):
                    total_size += member.size

                    if count > MAX_ARCHIVE_MEMBERS or total_size > MAX_EXTRACTED_SIZE:
                        raise ValueError("TAR exceeds extraction limits")

                    yield member

            archive.extractall(target, members=limited_members(), filter=data_filter)


TAR_READ_MODES: dict[Type, TarMode] = {
    Type.TAR: "r:",
    Type.TARGZ: "r:gz",
    Type.TARBZ2: "r:bz2",
    Type.TARXZ: "r:xz",
    Type.TARZST: "r:zst",
    Type.TZST: "r:zst",
}


class RemoteEntry(TypedDict):
    location: str
    sha256: str
    type: NotRequired[str]
    strip_prefix: NotRequired[str]


class DependencyEntry(TypedDict):
    destination: str
    remote: RemoteEntry
    condition: NotRequired[str | None]


@dataclass(frozen=True)
class Remote:
    location: str
    sha256: str
    type: Type
    strip_prefix: Path | None = None

    @classmethod
    def from_dict(
        cls, data: RemoteEntry, values: Mapping[str, SettingValue] | None = None
    ) -> Self:
        location = expand_string(data["location"], values)
        digest = expand_string(data["sha256"], values).lower()

        if len(digest) != SHA256_HEX_LENGTH or any(
            char not in SHA256_HEX_DIGITS for char in digest
        ):
            raise ValueError(f"Invalid SHA-256 digest: {digest}")

        override = data.get("type")
        if override is not None:
            override = expand_string(override, values)

        remote_type = Type.from_location(location, override)
        prefix = expand_string(data.get("strip_prefix", ""), values)
        prefix_path = Path(prefix)

        if (
            PureWindowsPath(prefix).anchor
            or "\\" in prefix
            or "\0" in prefix
            or ".." in prefix_path.parts
            or (os.name == "nt" and os.path.isreserved(prefix))
        ):
            raise ValueError(f"Invalid strip_prefix: {prefix!r}")

        return cls(
            location=location,
            sha256=digest,
            type=remote_type,
            strip_prefix=prefix_path if prefix_path.parts else None,
        )

    def download(self, destination: Path, temp_dir: Path | None = None) -> None:
        if self.strip_prefix is not None and self.type is Type.FILE:
            raise ValueError("strip_prefix requires an archive type")

        if self.type is not Type.FILE and destination.exists():
            raise FileExistsError(f"Archive destination already exists: {destination}")

        with TemporaryDirectory(
            prefix=TEMP_DIRECTORY_PREFIX, dir=temp_dir
        ) as temporary:
            temporary_path = Path(temporary)
            downloaded = temporary_path / "download"
            digest = hashlib.sha256()

            print(f"Downloading {self.location}", flush=True)
            with (
                urlopen(self.location, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response,
                downloaded.open("wb") as output,
            ):
                while chunk := response.read(CHUNK_SIZE):
                    digest.update(chunk)
                    output.write(chunk)

            actual = digest.hexdigest()

            if actual != self.sha256:
                raise ValueError(
                    f"SHA-256 mismatch:\n"
                    f"  URL:      {self.location}\n"
                    f"  Expected: {self.sha256}\n"
                    f"  Actual:   {actual}"
                )

            if self.type is not Type.FILE:
                extracted = temporary_path / "extracted"
                extracted.mkdir()
                self.type.unarchive(downloaded, extracted)
                downloaded = extracted

                if self.strip_prefix is not None:
                    downloaded = archive_subdirectory(extracted, self.strip_prefix)

            destination.parent.mkdir(parents=True, exist_ok=True)
            publish(downloaded, destination, self.type is not Type.FILE)


@dataclass(frozen=True)
class Dependency:
    destination: Path
    remote: Remote
    condition: str | None = None

    @classmethod
    def from_dict(
        cls, data: DependencyEntry, values: Mapping[str, SettingValue] | None = None
    ) -> Self:
        return cls(
            destination=Path(expand_string(data["destination"], values)),
            remote=Remote.from_dict(data["remote"], values),
            condition=data.get("condition"),
        )

    def is_enabled(self, values: Mapping[str, SettingValue]) -> bool:
        return self.condition is None or enabled(self.condition, values)

    def resolve_destination(self, project: Path, lock_path: Path | None = None) -> Path:
        relative = self.destination

        if (
            relative.anchor
            or not relative.parts
            or ".." in relative.parts
            or (os.name == "nt" and os.path.isreserved(relative))
        ):
            raise ValueError(f"Invalid destination: {relative}")

        destination = project / relative
        resolved = destination.resolve()

        if (
            not destination.parent.resolve().is_relative_to(project)
            or destination.is_symlink()
            or (lock_path is not None and resolved.is_relative_to(lock_path))
        ):
            raise ValueError(f"Unsafe destination: {relative}")

        return resolved

    def process(
        self,
        project: Path,
        values: Mapping[str, SettingValue],
        temp_dir: Path | None = None,
        *,
        lock_path: Path | None = None,
    ) -> None:
        if not self.is_enabled(values):
            return

        destination = self.resolve_destination(project, lock_path)
        self.remote.download(destination, temp_dir)
        print(f"Installed {destination}", flush=True)


OS_NAMES = {"win32": "win", "darwin": "mac", "linux": "linux"}
CPU_NAMES = {
    "amd64": "x64",
    "x86_64": "x64",
    "i386": "x86",
    "i686": "x86",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv7l": "arm",
}
INTEGER_SETTING_PATTERN = r"-?[0-9]+"
HOST_SETTINGS = ("host_os", "host_cpu")
TARGET_SETTINGS = ("target_os", "target_cpu")
COMPARE: dict[type[ast.cmpop], Callable[[ConditionValue, ConditionValue], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda item, items: item in cast(Container[ConditionValue], items),
    ast.NotIn: lambda item, items: item not in cast(Container[ConditionValue], items),
}


def valid_setting_name(name: str) -> bool:
    return name.isascii() and name.isidentifier() and not iskeyword(name)


def variables(
    settings: list[str], defaults: Mapping[str, object] | None = None
) -> dict[str, SettingValue]:
    host_machine = machine().lower()
    host_os = OS_NAMES.get(sys.platform, sys.platform)
    host_cpu = CPU_NAMES.get(host_machine, host_machine)
    values: dict[str, SettingValue] = {
        "host_os": host_os,
        "host_cpu": host_cpu,
        "target_os": host_os,
        "target_cpu": host_cpu,
    }

    defaults = {} if defaults is None else defaults
    for name, value in defaults.items():
        if not valid_setting_name(name):
            raise ValueError(f"Invalid variable name: {name!r}")

        if name in HOST_SETTINGS:
            raise ValueError(f"{name} is read-only")

        if not isinstance(value, (bool, str, int)):
            raise TypeError(f"Variable {name!r} must be a boolean, string, or integer")

        if name in TARGET_SETTINGS and not isinstance(value, str):
            raise TypeError(f"Variable {name!r} must be a string")

        values[name] = value

    for setting in settings:
        name, sep, raw = setting.partition("=")

        if not sep or not valid_setting_name(name):
            raise ValueError(f"Expected --set NAME=VALUE, got {setting!r}")

        if name in HOST_SETTINGS:
            raise ValueError(f"{name} is read-only")

        if name in TARGET_SETTINGS or isinstance(defaults.get(name), str):
            values[name] = raw
        elif raw.lower() in ("true", "false"):
            values[name] = raw.lower() == "true"
        elif fullmatch(INTEGER_SETTING_PATTERN, raw):
            values[name] = int(raw)
        else:
            values[name] = raw

        if name in defaults and type(values[name]) is not type(defaults[name]):
            raise ValueError(
                f"--set {name} requires a {type(defaults[name]).__name__} value"
            )

    return values


def enabled(source: str, values: Mapping[str, SettingValue]) -> bool:
    def visit(node: ast.expr) -> ConditionValue:
        match node:
            case ast.Constant(value=v) if type(v) in (bool, str, int):
                return cast(SettingValue, v)
            case ast.Name(id=name):
                return values[name]
            case ast.List(elts=items) | ast.Tuple(elts=items):
                return tuple(map(visit, items))
            case ast.UnaryOp(op=ast.Not(), operand=item):
                return not visit(item)
            case ast.UnaryOp(op=ast.USub() | ast.UAdd() as op, operand=item):
                value = visit(item)

                if type(value) is not int:
                    raise TypeError("Unary + and - require an integer")

                return -value if isinstance(op, ast.USub) else value
            case ast.BoolOp(op=op, values=items):
                is_or = isinstance(op, ast.Or)
                value = visit(items[0])

                for item in items[1:]:
                    if bool(value) == is_or:
                        return value

                    value = visit(item)

                return value
            case ast.Compare(left=left, ops=ops, comparators=items):
                previous = visit(left)
                for op, item in zip(ops, items):
                    current = visit(item)
                    if not COMPARE[type(op)](previous, current):
                        return False
                    previous = current
                return True

            case _:
                raise TypeError(
                    f"Unsupported condition expression: {type(node).__name__}"
                )

    tree = ast.parse(source, mode="eval").body
    # Validate even branches skipped by boolean short-circuiting.
    allowed = (
        ast.Constant,
        ast.Name,
        ast.Load,
        ast.List,
        ast.Tuple,
        ast.UnaryOp,
        ast.Not,
        ast.USub,
        ast.UAdd,
        ast.BoolOp,
        ast.And,
        ast.Or,
        ast.Compare,
        *COMPARE,
    )

    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise TypeError(f"Unsupported condition syntax: {type(node).__name__}")
        if isinstance(node, ast.Constant) and type(node.value) not in (bool, str, int):
            raise TypeError(f"Unsupported condition literal: {node.value!r}")
        if isinstance(node, ast.Name) and node.id not in values:
            raise ValueError(f"Undefined variable {node.id!r} in condition {source!r}")

    return bool(visit(tree))


def archive_subdirectory(extracted: Path, prefix: Path) -> Path:
    directory = extracted.resolve() / prefix

    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError(f"strip_prefix must name a directory in the archive: {prefix}")

    # Symlinks must stay inside the subtree when it becomes the destination.
    for link in directory.rglob("*"):
        if not link.is_symlink():
            continue

        relative_target = link.readlink()
        if relative_target.anchor:
            raise ValueError(
                f"Symlink leaves strip_prefix: {link.relative_to(directory)}"
            )

        target = link.parent
        for part in relative_target.parts:
            target = (target / part).resolve()
            if not target.is_relative_to(directory):
                raise ValueError(
                    f"Symlink leaves strip_prefix: {link.relative_to(directory)}"
                )

    return directory


def publish(source: Path, destination: Path, archive: bool) -> None:
    try:
        source.replace(destination)
        return
    except OSError as error:
        if error.errno != EXDEV:
            raise

    if archive:
        with TemporaryDirectory(
            prefix=TEMP_DIRECTORY_PREFIX, dir=destination.parent
        ) as temporary:
            sibling = Path(temporary) / "archive"
            copytree(source, sibling, symlinks=True)
            sibling.replace(destination)
    else:
        # Atomic replacement requires the final copy to be on the destination volume.
        with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
            sibling = Path(handle.name)
        try:
            copy2(source, sibling)
            sibling.replace(destination)
        finally:
            sibling.unlink(missing_ok=True)


def expand_string(source: str, values: Mapping[str, SettingValue] | None) -> str:
    if values is None:
        return source

    formatter = Formatter()
    parts: list[str] = []

    for literal, name, format_spec, conversion in formatter.parse(source):
        parts.append(literal)

        if name is None:
            continue

        if not valid_setting_name(name) or format_spec or conversion:
            raise ValueError(f"Expected a variable name in placeholder {{{name}}}")

        if name not in values:
            raise ValueError(f"Undefined variable {name!r} in package placeholder")

        parts.append(str(values[name]))

    return "".join(parts)


def select_dependencies(
    entries: list[DependencyEntry],
    project: Path,
    values: Mapping[str, SettingValue],
    lock_path: Path,
) -> list[Dependency]:
    selected: list[Dependency] = []
    destinations: dict[Path, int] = {}

    for index, entry in enumerate(entries, start=1):
        condition = entry.get("condition")
        matches = condition is None or enabled(condition, values)
        dependency = Dependency.from_dict(entry, values)

        if not matches:
            continue

        destination = dependency.resolve_destination(project, lock_path)
        backup = destination.with_name(destination.name + BACKUP_SUFFIX)
        for previous in destinations:
            previous_backup = previous.with_name(previous.name + BACKUP_SUFFIX)
            if (
                destination.is_relative_to(previous)
                or previous.is_relative_to(destination)
                or destination.is_relative_to(previous_backup)
                or previous_backup.is_relative_to(destination)
                or previous.is_relative_to(backup)
                or backup.is_relative_to(previous)
            ) and destination != previous:
                raise ValueError(
                    f"Overlapping installation destinations: {previous} and {destination}"
                )

        previous_index = destinations.get(destination)

        if previous_index is not None:
            relative = destination.relative_to(project)
            raise ValueError(
                f"Duplicate destination {relative.as_posix()!r}: "
                f"manifest entries {previous_index} and {index} both match"
            )

        destinations[destination] = index
        selected.append(dependency)

    return selected


LOCK_PACKAGES: Literal["packages"] = "packages"
LOCK_VARIABLES: Literal["variables"] = "variables"
RECORD_SHA256: Literal["sha256"] = "sha256"
RECORD_TYPE: Literal["type"] = "type"
RECORD_STRIP_PREFIX: Literal["strip_prefix"] = "strip_prefix"
RECORD_RECOVERY_REQUIRED: Literal["recovery_required"] = "recovery_required"
LOCK_FIELDS = frozenset((LOCK_PACKAGES, LOCK_VARIABLES))
RECORD_STRING_FIELDS = (RECORD_SHA256, RECORD_TYPE, RECORD_STRIP_PREFIX)
RECORD_FIELDS = frozenset((*RECORD_STRING_FIELDS, RECORD_RECOVERY_REQUIRED))


class InstallRecord(TypedDict):
    sha256: str
    type: str
    strip_prefix: str
    recovery_required: bool


class InstallationState(TypedDict):
    packages: dict[str, InstallRecord]
    variables: dict[str, str]


class InvalidInstallationStateError(ValueError):
    pass


def read_installations(lock: BinaryIO, lock_path: Path) -> InstallationState:
    recovery = lock_path.with_name(lock_path.name + STATE_RECOVERY_SUFFIX)
    lock.seek(0)
    contents = recovery.read_bytes() if recovery.exists() else lock.read()

    raw: object = (
        json.loads(contents) if contents else {LOCK_PACKAGES: {}, LOCK_VARIABLES: {}}
    )

    if not isinstance(raw, dict):
        raise InvalidInstallationStateError("Invalid installation state in lock file")

    data = cast(dict[str, object], raw)
    if frozenset(data) != LOCK_FIELDS:
        raise InvalidInstallationStateError("Invalid installation state in lock file")

    raw_installed = data[LOCK_PACKAGES]
    raw_settings = data[LOCK_VARIABLES]

    if not isinstance(raw_installed, dict) or not isinstance(raw_settings, dict):
        raise InvalidInstallationStateError(
            "Invalid packages or variables in lock file"
        )

    installed = cast(dict[object, object], raw_installed)
    settings = cast(dict[object, object], raw_settings)

    for name, value in settings.items():
        if (
            not isinstance(name, str)
            or not valid_setting_name(name)
            or name in HOST_SETTINGS
            or not isinstance(value, str)
        ):
            raise InvalidInstallationStateError(
                "Invalid packages or variables in lock file"
            )

    for path, record in installed.items():
        if not isinstance(path, str) or not isinstance(record, dict):
            raise InvalidInstallationStateError(
                "Invalid installation state in lock file"
            )

        fields = cast(dict[str, object], record)
        if (
            frozenset(fields) != RECORD_FIELDS
            or not all(isinstance(fields[field], str) for field in RECORD_STRING_FIELDS)
            or not isinstance(fields[RECORD_RECOVERY_REQUIRED], bool)
        ):
            raise InvalidInstallationStateError(
                "Invalid installation state in lock file"
            )

    if recovery.exists():
        replace_installation_state(lock, contents)
        recovery.unlink()

    return InstallationState(
        packages=cast(dict[str, InstallRecord], raw_installed),
        variables=cast(dict[str, str], raw_settings),
    )


def replace_installation_state(lock: BinaryIO, contents: bytes) -> None:
    lock.seek(0)
    lock.write(contents)
    lock.truncate()
    lock.flush()
    os.fsync(lock.fileno())


def write_installations(
    lock: BinaryIO, lock_path: Path, state: InstallationState
) -> None:
    contents = (json.dumps(state, sort_keys=True, indent=2) + "\n").encode("utf-8")
    recovery = lock_path.with_name(lock_path.name + STATE_RECOVERY_SUFFIX)

    with NamedTemporaryFile(dir=lock_path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    try:
        temporary.replace(recovery)
        replace_installation_state(lock, contents)
        recovery.unlink()
    finally:
        temporary.unlink(missing_ok=True)


def install_dependency(
    dependency: Dependency,
    project: Path,
    lock_path: Path,
    lock: BinaryIO,
    state: InstallationState,
    temp_dir: Path | None,
) -> None:
    records = state[LOCK_PACKAGES]
    destination = dependency.resolve_destination(project, lock_path)
    key = str(destination)
    remote = dependency.remote
    identity: InstallRecord = {
        RECORD_SHA256: remote.sha256,
        RECORD_TYPE: remote.type.value,
        RECORD_STRIP_PREFIX: remote.strip_prefix.as_posix()
        if remote.strip_prefix
        else "",
        RECORD_RECOVERY_REQUIRED: False,
    }
    previous = records.get(key)
    backup = destination.with_name(destination.name + BACKUP_SUFFIX)

    if backup.exists() or backup.is_symlink():
        if previous is None or backup.is_symlink():
            raise FileExistsError(f"Unrecognized installation backup: {backup}")

        if previous[RECORD_RECOVERY_REQUIRED]:
            if destination.is_dir():
                rmtree(destination)
            elif destination.exists():
                destination.unlink()

            backup.replace(destination)
        elif backup.is_dir():
            rmtree(backup)
        else:
            backup.unlink()

    exists = (
        destination.is_dir() if remote.type is not Type.FILE else destination.is_file()
    )
    if exists and previous == identity:
        print(f"Already installed {destination}", flush=True)
        return

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(
        prefix=TEMP_DIRECTORY_PREFIX, dir=destination.parent
    ) as temporary:
        staged = Path(temporary) / "package"
        remote.download(staged, temp_dir)

        records[key] = {**identity, RECORD_RECOVERY_REQUIRED: True}
        write_installations(lock, lock_path, state)

        moved = False
        try:
            if destination.exists():
                destination.replace(backup)
                moved = True

            staged.replace(destination)
        except BaseException:
            records[key] = {**identity, RECORD_RECOVERY_REQUIRED: True}
            if moved:
                if destination.is_dir():
                    rmtree(destination)
                elif destination.exists():
                    destination.unlink()

                backup.replace(destination)
            raise

        records[key] = identity
        write_installations(lock, lock_path, state)

        if moved:
            if backup.is_dir():
                rmtree(backup)
            else:
                backup.unlink()

    print(f"Installed {destination}", flush=True)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Dependency JSON file")
    parser.add_argument(
        "--temp-dir",
        type=Path,
        help="Existing directory for temporary downloads and extraction",
    )
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Set a target or custom variable (repeatable; saved in the lock file until overridden)",
    )
    args = parser.parse_args()

    try:
        project = Path.cwd().resolve()
        manifest = args.manifest.resolve()
        document: object = json.loads(manifest.read_text(encoding="utf-8"))

        if not isinstance(document, dict):
            raise TypeError("Manifest must be an object with a packages array")

        manifest_fields = cast(dict[str, object], document)
        entries = manifest_fields.get("packages")
        defaults = manifest_fields.get("vars", {})

        if not isinstance(defaults, dict):
            raise TypeError("Manifest vars must be an object")
        if not isinstance(entries, list):
            raise TypeError("Manifest packages must be an array")

        # Keep the lock file so concurrent runs of this manifest lock the same file.
        lock_path = manifest.with_name(manifest.name + LOCK_SUFFIX).resolve()
        with os.fdopen(
            os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666), "r+b"
        ) as lock:
            if os.name == "nt":
                lock.seek(LOCK_OFFSET)
                locking(lock.fileno(), LK_LOCK, LOCK_BYTES)
            else:
                flock(lock, LOCK_EX)

            state = read_installations(lock, lock_path)
            settings = dict(state[LOCK_VARIABLES])
            # Validate CLI syntax before merging it with saved assignments.
            variables(args.set, cast(dict[str, object], defaults))
            for setting in args.set:
                name, _, raw = setting.partition("=")
                settings[name] = raw
            values = variables(
                [f"{name}={raw}" for name, raw in settings.items()],
                cast(dict[str, object], defaults),
            )

            selected = select_dependencies(
                cast(list[DependencyEntry], entries),
                project,
                values,
                lock_path,
            )

            state[LOCK_VARIABLES] = settings
            write_installations(lock, lock_path, state)

            for dependency in selected:
                install_dependency(
                    dependency, project, lock_path, lock, state, args.temp_dir
                )

            destinations = {
                str(dependency.resolve_destination(project, lock_path))
                for dependency in selected
            }
            state[LOCK_PACKAGES] = {
                path: record
                for path, record in state[LOCK_PACKAGES].items()
                if path in destinations
            }
            write_installations(lock, lock_path, state)

    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        SyntaxError,
        RuntimeError,
        TarError,
        BadZipFile,
        EOFError,
        AttributeError,
    ) as error:
        parser.exit(EXIT_FAILURE, f"loader: error: {error}\n")


if __name__ == "__main__":
    main()
