# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "filelock>=4.3",
#     "httpx>=0.28",
#     "pydantic>=2.14",
#     "rich>=15.0",
# ]
# ///
"""Download and provision pinned dependencies from a DEPS manifest."""

from __future__ import annotations

import sys

MIN_PYTHON_VERSION = (3, 14)

if sys.version_info < MIN_PYTHON_VERSION:
    major, minor = MIN_PYTHON_VERSION
    sys.exit(f"Python {major}.{minor} or newer is required.")


import ast
import hashlib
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
from tempfile import NamedTemporaryFile, TemporaryDirectory, gettempdir
from typing import Literal, Self, cast
from zipfile import BadZipFile, ZipFile

from filelock import FileLock
from httpx import URL, Client, HTTPError, HTTPTransport
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TransferSpeedColumn,
)

EXIT_FAILURE = 1

CHUNK_SIZE = 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 30
DOWNLOAD_RETRIES = 3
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

type SettingValue = StrictBool | StrictInt | StrictStr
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

        path = URL(location).path.lower()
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


class RemoteEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    location: str
    sha256: str
    type: str | None = None
    strip_prefix: str = ""


class DependencyEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    destination: str
    remote: RemoteEntry
    condition: str | None = None


@dataclass(frozen=True)
class Remote:
    location: str
    sha256: str
    type: Type
    strip_prefix: Path | None = None

    @classmethod
    def from_entry(
        cls, data: RemoteEntry, values: Mapping[str, SettingValue] | None = None
    ) -> Self:
        location = expand_string(data.location, values)
        digest = expand_string(data.sha256, values).lower()

        if len(digest) != SHA256_HEX_LENGTH or any(
            char not in SHA256_HEX_DIGITS for char in digest
        ):
            raise ValueError(f"Invalid SHA-256 digest: {digest}")

        override = data.type
        if override is not None:
            override = expand_string(override, values)

        remote_type = Type.from_location(location, override)

        prefix = expand_string(data.strip_prefix, values)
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

    def _stream_http(
        self,
        client: Client,
        downloaded: Path,
        update_digest: Callable[[bytes], None],
    ) -> None:
        label = Path(URL(self.location).path).name or self.location

        with (
            Progress(
                TextColumn("[bold blue]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                transient=True,
            ) as progress,
            client.stream("GET", self.location) as response,
            downloaded.open("wb") as output,
        ):
            response.raise_for_status()

            length_header = response.headers.get("Content-Length")
            total = (
                int(length_header)
                if length_header is not None and length_header.isdigit()
                else None
            )
            task = progress.add_task(label, total=total)

            for chunk in response.iter_bytes(CHUNK_SIZE):
                update_digest(chunk)
                output.write(chunk)
                progress.update(task, advance=len(chunk))

    def download(
        self,
        destination: Path,
        temp_dir: Path | None = None,
        *,
        client: Client | None = None,
    ) -> None:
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

            if client is None:
                transport = HTTPTransport(retries=DOWNLOAD_RETRIES)
                with Client(
                    follow_redirects=True,
                    timeout=DOWNLOAD_TIMEOUT_SECONDS,
                    transport=transport,
                ) as owned_client:
                    self._stream_http(owned_client, downloaded, digest.update)
            else:
                self._stream_http(client, downloaded, digest.update)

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
    def from_entry(
        cls, data: DependencyEntry, values: Mapping[str, SettingValue] | None = None
    ) -> Self:
        return cls(
            destination=Path(expand_string(data.destination, values)),
            remote=Remote.from_entry(data.remote, values),
            condition=data.condition,
        )

    def resolve_destination(
        self,
        project: Path,
        protected_paths: tuple[Path, ...] = (),
    ) -> Path:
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
            or any(resolved.is_relative_to(path) for path in protected_paths)
        ):
            raise ValueError(f"Unsafe destination: {relative}")

        return resolved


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


type ManifestLiteral = (
    SettingValue | None | list[ManifestLiteral] | dict[str, ManifestLiteral]
)


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    vars: dict[str, SettingValue] = Field(default_factory=dict)
    includes: list[str] = Field(default_factory=list)
    packages: list[DependencyEntry] = Field(default_factory=list[DependencyEntry])


@dataclass(frozen=True)
class ScopedPackage:
    manifest: Path
    index: int
    entry: DependencyEntry
    values: Mapping[str, SettingValue]


def evaluate_literal(node: ast.expr, manifest: Path) -> ManifestLiteral:
    match node:
        case ast.Constant(value=v) if type(v) in (bool, str, int) or v is None:
            return cast(SettingValue | None, v)
        case ast.UnaryOp(op=ast.USub() | ast.UAdd() as op, operand=item):
            value = evaluate_literal(item, manifest)

            if type(value) is not int:
                raise TypeError("Unary + and - require an integer")

            return -value if isinstance(op, ast.USub) else value
        case ast.List(elts=items):
            return [evaluate_literal(item, manifest) for item in items]
        case ast.Dict(keys=keys, values=items):
            result: dict[str, ManifestLiteral] = {}

            for key_node, value_node in zip(keys, items):
                if key_node is None:
                    raise TypeError(
                        f"Dictionary unpacking is not supported in {manifest}"
                    )

                key = evaluate_literal(key_node, manifest)
                if not isinstance(key, str):
                    raise TypeError(
                        f"Manifest dictionary keys must be strings, got {type(key).__name__}"
                    )

                if key in result:
                    raise ValueError(f"Duplicate dictionary key {key!r} in {manifest}")

                result[key] = evaluate_literal(value_node, manifest)

            return result
        case _:
            raise TypeError(
                f"Unsupported manifest expression {type(node).__name__} in {manifest}"
            )


def parse_manifest(manifest: Path) -> Manifest:
    tree = ast.parse(
        manifest.read_text(encoding="utf-8"),
        filename=str(manifest),
        mode="exec",
    )

    sections: dict[str, ManifestLiteral] = {}

    for statement in tree.body:
        if (
            not isinstance(statement, ast.Assign)
            or len(statement.targets) != 1
            or not isinstance(statement.targets[0], ast.Name)
        ):
            raise SyntaxError(
                f"Manifest statements must be top-level assignments in {manifest}"
            )

        name = statement.targets[0].id
        if name in sections:
            raise ValueError(f"Duplicate manifest section {name!r} in {manifest}")

        sections[name] = evaluate_literal(statement.value, manifest)

    parsed = Manifest.model_validate(sections)
    variables([], parsed.vars)

    return parsed


def resolve_include(
    raw_path: str,
    project: Path,
    values: Mapping[str, SettingValue],
    protected_paths: tuple[Path, ...],
) -> Path:
    expanded = expand_string(raw_path, values)
    relative = Path(expanded)

    if (
        PureWindowsPath(expanded).anchor
        or "\\" in expanded
        or "\0" in expanded
        or relative.anchor
        or not relative.parts
        or ".." in relative.parts
        or (os.name == "nt" and os.path.isreserved(relative))
    ):
        raise ValueError(f"Invalid include path: {expanded!r}")

    candidate = project / relative
    resolved = candidate.resolve()

    if (
        not candidate.parent.resolve().is_relative_to(project)
        or not resolved.is_relative_to(project)
        or candidate.is_symlink()
        or resolved in protected_paths
        or resolved.is_dir()
    ):
        raise ValueError(f"Unsafe include path: {expanded!r}")

    return resolved


def collect_packages(
    manifest_path: Path,
    project: Path,
    settings: list[str],
    protected_paths: tuple[Path, ...],
    *,
    parent_defaults: Mapping[str, SettingValue] | None = None,
    active_stack: tuple[Path, ...] = (),
    seen: set[Path] | None = None,
    root_manifest: Manifest | None = None,
) -> list[ScopedPackage]:
    if seen is None:
        seen = set()

    if manifest_path in active_stack:
        chain = " -> ".join(str(path) for path in (*active_stack, manifest_path))
        raise ValueError(f"Circular include: {chain}")

    if manifest_path in seen:
        raise ValueError(f"Duplicate include: {manifest_path}")

    seen.add(manifest_path)
    stack = (*active_stack, manifest_path)

    manifest = (
        root_manifest if root_manifest is not None else parse_manifest(manifest_path)
    )

    inherited = {} if parent_defaults is None else dict(parent_defaults)
    local_defaults = {**inherited, **manifest.vars}
    values = variables(settings, local_defaults)

    packages: list[ScopedPackage] = []

    for raw_include in manifest.includes:
        include_path = resolve_include(raw_include, project, values, protected_paths)
        packages.extend(
            collect_packages(
                include_path,
                project,
                settings,
                protected_paths,
                parent_defaults=local_defaults,
                active_stack=stack,
                seen=seen,
            )
        )

    for index, entry in enumerate(manifest.packages, start=1):
        packages.append(
            ScopedPackage(
                manifest=manifest_path,
                index=index,
                entry=entry,
                values=values,
            )
        )

    return packages


def format_package_origin(package: ScopedPackage, project: Path) -> str:
    try:
        manifest_label = package.manifest.relative_to(project).as_posix()
    except ValueError:
        manifest_label = str(package.manifest)

    return f"{manifest_label} entry {package.index}"


def select_dependencies(
    packages: list[ScopedPackage],
    project: Path,
    protected_paths: tuple[Path, ...],
) -> list[Dependency]:
    selected: list[Dependency] = []
    destinations: dict[Path, ScopedPackage] = {}

    for scoped in packages:
        condition = scoped.entry.condition
        matches = condition is None or enabled(condition, scoped.values)
        dependency = Dependency.from_entry(scoped.entry, scoped.values)

        if not matches:
            continue

        destination = dependency.resolve_destination(project, protected_paths)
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

        previous_package = destinations.get(destination)

        if previous_package is not None:
            relative = destination.relative_to(project)
            first = format_package_origin(previous_package, project)
            second = format_package_origin(scoped, project)

            raise ValueError(
                f"Duplicate destination {relative.as_posix()!r}: "
                f"{first} and {second} both match"
            )

        destinations[destination] = scoped
        selected.append(dependency)

    return selected


class InstallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    sha256: str
    type: str
    strip_prefix: str = ""
    recovery_required: bool = False


class InstallationState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    packages: dict[str, InstallRecord] = Field(default_factory=dict)
    variables: dict[str, str] = Field(default_factory=dict)

    @field_validator("variables")
    @classmethod
    def validate_variables(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not valid_setting_name(name) or name in HOST_SETTINGS:
                raise ValueError(f"Invalid variable {name!r} in lock file")

        return value


def read_installations(state_path: Path) -> InstallationState:
    if not state_path.exists():
        return InstallationState()

    contents = state_path.read_bytes()
    if not contents:
        return InstallationState()

    return InstallationState.model_validate_json(contents)


def write_installations(state_path: Path, state: InstallationState) -> None:
    contents = (state.model_dump_json(indent=2) + "\n").encode("utf-8")

    with NamedTemporaryFile(dir=state_path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    try:
        temporary.replace(state_path)
    finally:
        temporary.unlink(missing_ok=True)


def install_dependency(
    dependency: Dependency,
    project: Path,
    state_path: Path,
    protected_paths: tuple[Path, ...],
    state: InstallationState,
    client: Client,
    temp_dir: Path | None,
) -> None:
    records = state.packages
    destination = dependency.resolve_destination(project, protected_paths)
    key = str(destination)
    remote = dependency.remote

    identity = InstallRecord(
        sha256=remote.sha256,
        type=remote.type.value,
        strip_prefix=remote.strip_prefix.as_posix() if remote.strip_prefix else "",
        recovery_required=False,
    )

    previous = records.get(key)
    backup = destination.with_name(destination.name + BACKUP_SUFFIX)

    if backup.exists() or backup.is_symlink():
        if previous is None or backup.is_symlink():
            raise FileExistsError(f"Unrecognized installation backup: {backup}")

        if previous.recovery_required:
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
        remote.download(staged, temp_dir, client=client)

        records[key] = identity.model_copy(update={"recovery_required": True})
        write_installations(state_path, state)

        moved = False
        try:
            if destination.exists():
                destination.replace(backup)
                moved = True

            staged.replace(destination)
        except BaseException:
            records[key] = identity.model_copy(update={"recovery_required": True})

            if moved:
                if destination.is_dir():
                    rmtree(destination)
                elif destination.exists():
                    destination.unlink()

                backup.replace(destination)

            raise

        records[key] = identity
        write_installations(state_path, state)

        if moved:
            if backup.is_dir():
                rmtree(backup)
            else:
                backup.unlink()

    print(f"Installed {destination}", flush=True)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "manifest",
        nargs="?",
        type=Path,
        default=Path("DEPS"),
        help="Dependency manifest file (default: DEPS)",
    )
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
        root_manifest = parse_manifest(manifest)

        state_path = manifest.with_name(manifest.name + LOCK_SUFFIX).resolve()
        state_key = hashlib.sha256(str(state_path).encode("utf-8")).hexdigest()
        guard_path = (
            Path(gettempdir()) / f"{TEMP_DIRECTORY_PREFIX}{state_key}{LOCK_SUFFIX}"
        )
        protected_paths = (state_path,)

        with FileLock(guard_path):
            state = read_installations(state_path)
            settings = dict(state.variables)

            # Validate CLI syntax before merging it with saved assignments.
            variables(args.set, root_manifest.vars)

            for setting in args.set:
                name, _, raw = setting.partition("=")
                settings[name] = raw

            packages = collect_packages(
                manifest,
                project,
                [f"{name}={raw}" for name, raw in settings.items()],
                protected_paths,
                root_manifest=root_manifest,
            )
            selected = select_dependencies(packages, project, protected_paths)

            state.variables = settings
            write_installations(state_path, state)

            transport = HTTPTransport(retries=DOWNLOAD_RETRIES)
            with Client(
                follow_redirects=True,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
                transport=transport,
            ) as client:
                for dependency in selected:
                    install_dependency(
                        dependency,
                        project,
                        state_path,
                        protected_paths,
                        state,
                        client,
                        args.temp_dir,
                    )

            destinations = {
                str(dependency.resolve_destination(project, protected_paths))
                for dependency in selected
            }
            state.packages = {
                path: record
                for path, record in state.packages.items()
                if path in destinations
            }
            write_installations(state_path, state)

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
        HTTPError,
        ValidationError,
    ) as error:
        parser.exit(EXIT_FAILURE, f"loader: error: {error}\n")


if __name__ == "__main__":
    main()
