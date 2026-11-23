# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "filelock>=4.3",
#     "httpx>=0.28",
#     "pydantic>=2.14",
# ]
# ///
"""Download, cache and provision pinned dependencies from a DEPS manifest.

Archives are kept in a cache directory (default: .cache/vendor) and are
extracted straight into the work tree, so a deleted tree can be restored from
the cache without touching the network.

Commands:
  sync    install or update dependencies
  status  show what is installed and cached
  remove remove installed dependencies (optionally their cached archives)
"""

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
import threading
from argparse import SUPPRESS, ArgumentParser, Namespace
from collections import defaultdict
from collections.abc import Callable, Container, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import Enum
from keyword import iskeyword
from pathlib import Path, PurePosixPath, PureWindowsPath
from platform import machine
from re import fullmatch, sub
from shutil import copyfile, rmtree
from stat import S_ISLNK, S_IWRITE, S_IXGRP, S_IXOTH, S_IXUSR
from string import Formatter
from tarfile import TarError, TarFile, TarInfo, data_filter
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal, Protocol, Self, cast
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


class BinarySink(Protocol):
    def write(self, data: bytes, /) -> int: ...


TOOL_NAME = "vendor"
ENV_CACHE_DIR = "VENDOR_CACHE_DIR"
DEFAULT_CACHE_DIR = Path(".cache") / TOOL_NAME

CACHE_ARCHIVES_DIR = "archives"
CACHE_STATE_DIR = "state"
CACHE_LOCKS_DIR = "locks"
CACHE_BACKUPS_DIR = "backups"
CACHE_IGNORE_FILE = ".gitignore"

STAGING_PREFIX = f".{TOOL_NAME}-"
STAGING_DIR_NAME = "extracted"
STAGING_FILE_NAME = "package"
DOWNLOAD_TEMP_SUFFIX = ".part"

COMMAND_SYNC = "sync"
COMMAND_STATUS = "status"
COMMAND_REMOVE = "remove"

EXIT_FAILURE = 1

CHUNK_SIZE = 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 30
DOWNLOAD_RETRIES = 3
DEFAULT_DOWNLOAD_JOBS = 8
SHA256_HEX_LENGTH = 64
SHA256_HEX_DIGITS = "0123456789abcdef"

MAX_EXTRACTED_SIZE = 16 * 1024**3  # 16 GiB
MAX_ARCHIVE_MEMBERS = 100_000
ZIP_UNIX_SYSTEM = 3
ZIP_UNIX_MODE_SHIFT = 16
UNIX_EXECUTE_BITS = S_IXUSR | S_IXGRP | S_IXOTH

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


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)

    return digest.hexdigest()


def remove_path(path: Path) -> None:

    def make_writable(function: Callable[[str], object], name: str, _: object) -> None:
        os.chmod(name, S_IWRITE)
        function(name)

    if path.is_junction():
        os.rmdir(path)
    elif path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        rmtree(path, onexc=make_writable)
    elif path.exists():
        path.unlink()


@dataclass(frozen=True)
class Cache:
    root: Path

    @property
    def archives(self) -> Path:
        return self.root / CACHE_ARCHIVES_DIR

    @staticmethod
    def _key(manifest: Path) -> str:
        return hashlib.sha256(str(manifest).encode("utf-8")).hexdigest()[:16]

    def state_path(self, manifest: Path) -> Path:
        return self.root / CACHE_STATE_DIR / f"{self._key(manifest)}.json"

    def lock_path(self, manifest: Path) -> Path:
        return self.root / CACHE_LOCKS_DIR / f"{self._key(manifest)}.lock"

    def archive_path(self, remote: Remote) -> Path:
        return self.archives / remote.archive_name()

    def backup_path(self, manifest: Path, destination: Path) -> Path:
        digest = hashlib.sha256(os.fsencode(destination)).hexdigest()
        return self.root / CACHE_BACKUPS_DIR / self._key(manifest) / digest

    def ensure(self) -> None:
        for directory in (
            self.archives,
            self.root / CACHE_STATE_DIR,
            self.root / CACHE_LOCKS_DIR,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        ignore = self.root / CACHE_IGNORE_FILE
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")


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

        if prefix_path.parts and remote_type is Type.FILE:
            raise ValueError("strip_prefix requires an archive type")

        return cls(
            location=location,
            sha256=digest,
            type=remote_type,
            strip_prefix=prefix_path if prefix_path.parts else None,
        )

    def archive_name(self) -> str:
        name = Path(URL(self.location).path).name
        readable = sub(r"[^A-Za-z0-9._-]", "_", name)[-100:].lstrip(".")
        return f"{self.sha256}-{readable or 'download'}"

    def unpack(self, archive: Path, staging: Path) -> Path:
        if self.type is Type.FILE:
            staged = staging / STAGING_FILE_NAME
            copyfile(archive, staged)
            return staged

        extracted = staging / STAGING_DIR_NAME
        extracted.mkdir()
        self.type.unarchive(archive, extracted)

        if self.strip_prefix is not None:
            return archive_subdirectory(extracted, self.strip_prefix)

        return extracted


class Fetcher:
    def __init__(
        self, cache: Cache, client: Client, log: Callable[[str], None]
    ) -> None:
        self._cache = cache
        self._client = client
        self.log = log
        self._guard = threading.Lock()
        self._locks: defaultdict[Path, threading.Lock] = defaultdict(threading.Lock)

    def fetch(self, remote: Remote) -> Path:
        path = self._cache.archive_path(remote)

        with self._guard:
            lock = self._locks[path]

        # One thread per archive; others needing the same archive wait and then hit the cache.
        with lock:
            if path.is_file():
                if file_sha256(path) == remote.sha256:
                    self.log(f"Cached {path.name}")
                    return path

                self.log(f"Discarding corrupt cached archive {path.name}")
                path.unlink()

            path.parent.mkdir(parents=True, exist_ok=True)
            self.log(f"Downloading {remote.location}")

            with NamedTemporaryFile(
                dir=path.parent, prefix=".", suffix=DOWNLOAD_TEMP_SUFFIX, delete=False
            ) as handle:
                part = Path(handle.name)
                try:
                    actual = self._download(remote, handle)
                    if actual != remote.sha256:
                        raise ValueError(
                            f"SHA-256 mismatch:\n"
                            f"  URL:      {remote.location}\n"
                            f"  Expected: {remote.sha256}\n"
                            f"  Actual:   {actual}"
                        )
                except BaseException:
                    part.unlink(missing_ok=True)
                    raise

            try:
                part.replace(path)
            finally:
                part.unlink(missing_ok=True)

        return path

    def _download(self, remote: Remote, output: BinarySink) -> str:
        digest = hashlib.sha256()

        with self._client.stream("GET", remote.location) as response:
            response.raise_for_status()

            for chunk in response.iter_bytes(CHUNK_SIZE):
                digest.update(chunk)
                output.write(chunk)

        return digest.hexdigest()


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
            # Neither inside a protected path nor a parent that would replace one.
            or any(
                resolved.is_relative_to(path) or path.is_relative_to(resolved)
                for path in protected_paths
            )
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
    settings: list[str], defaults: Mapping[str, SettingValue] | None = None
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
        or any(resolved.is_relative_to(path) for path in protected_paths)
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
        for previous in destinations:
            if destination.is_relative_to(previous) or previous.is_relative_to(
                destination
            ):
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

    packages: dict[str, InstallRecord] = {}
    variables: dict[str, str] = {}

    @field_validator("variables")
    @classmethod
    def validate_variables(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not valid_setting_name(name) or name in HOST_SETTINGS:
                raise ValueError(f"Invalid variable {name!r} in state file")

        return value


def read_installations(state_path: Path) -> InstallationState:
    if not state_path.exists():
        return InstallationState()

    contents = state_path.read_bytes()
    if not contents:
        raise ValueError(f"Installation state is empty: {state_path}")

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


@dataclass(frozen=True)
class Job:
    dependency: Dependency
    destination: Path
    key: str
    identity: InstallRecord
    backup: Path

    @property
    def label(self) -> str:
        return str(self.destination)


class Installer:
    def __init__(
        self,
        project: Path,
        state_path: Path,
        cache: Cache,
        manifest: Path,
        state: InstallationState,
        protected_paths: tuple[Path, ...],
    ) -> None:
        self.project = project
        self.state_path = state_path
        self.cache = cache
        self.manifest = manifest
        self.state = state
        self.protected_paths = protected_paths
        self._lock = threading.Lock()

    def save(self) -> None:
        with self._lock:
            write_installations(self.state_path, self.state)

    def prune_records(self, keep: set[str]) -> None:
        with self._lock:
            self.state.packages = {
                path: record
                for path, record in self.state.packages.items()
                if path in keep
            }
            write_installations(self.state_path, self.state)

    def remove_records(self, keys: Sequence[str]) -> None:
        with self._lock:
            for key in keys:
                self.state.packages.pop(key, None)
            write_installations(self.state_path, self.state)

    def _set_record(self, key: str, record: InstallRecord | None) -> None:
        with self._lock:
            if record is None:
                self.state.packages.pop(key, None)
            else:
                self.state.packages[key] = record

            write_installations(self.state_path, self.state)

    def job_for(self, dependency: Dependency) -> Job:
        destination = dependency.resolve_destination(self.project, self.protected_paths)
        remote = dependency.remote

        identity = InstallRecord(
            sha256=remote.sha256,
            type=remote.type.value,
            strip_prefix=remote.strip_prefix.as_posix() if remote.strip_prefix else "",
            recovery_required=False,
        )

        return Job(
            dependency=dependency,
            destination=destination,
            key=str(destination),
            identity=identity,
            backup=self.cache.backup_path(self.manifest, destination),
        )

    def is_installed(self, job: Job) -> bool:
        remote_type = job.dependency.remote.type
        present = (
            job.destination.is_dir()
            if remote_type is not Type.FILE
            else job.destination.is_file()
        )
        return present and self.state.packages.get(job.key) == job.identity

    def recover(self, job: Job) -> None:
        previous = self.state.packages.get(job.key)
        backup = job.backup

        if not (backup.exists() or backup.is_symlink()):
            return

        if previous is None or backup.is_symlink():
            raise FileExistsError(f"Unrecognized installation backup: {backup}")

        if previous.recovery_required:
            job.destination.parent.mkdir(parents=True, exist_ok=True)
            if os.stat(backup.parent).st_dev != os.stat(job.destination.parent).st_dev:
                raise OSError(
                    f"Cannot atomically restore backup across filesystems: {backup}"
                )
            remove_path(job.destination)
            backup.replace(job.destination)
        else:
            remove_path(backup)

    def install(self, job: Job, archive: Path, log: Callable[[str], None]) -> None:
        remote = job.dependency.remote
        destination = job.destination
        previous = self.state.packages.get(job.key)

        destination.parent.mkdir(parents=True, exist_ok=True)
        job.backup.parent.mkdir(parents=True, exist_ok=True)

        # Backups and installs are renamed atomically; cross-device copies are unsafe.
        if os.stat(destination.parent).st_dev != os.stat(job.backup.parent).st_dev:
            raise OSError(
                f"Cache backup and installation must share a filesystem: "
                f"{job.backup.parent} and {destination.parent}"
            )

        # Staging lives beside the destination so the final rename never crosses volumes.
        with TemporaryDirectory(prefix=STAGING_PREFIX, dir=destination.parent) as temp:
            staged = remote.unpack(archive, Path(temp))

            self._set_record(
                job.key, job.identity.model_copy(update={"recovery_required": True})
            )

            moved = False
            try:
                if destination.exists():
                    destination.replace(job.backup)
                    moved = True

                staged.replace(destination)
            except BaseException:
                if moved:
                    remove_path(destination)
                    job.backup.replace(destination)

                self._set_record(job.key, previous)
                raise

            self._set_record(job.key, job.identity)

            if moved:
                remove_path(job.backup)

        log(f"Installed {destination}")


def resolve_cache_dir(argument: Path | None, project: Path) -> Path:
    if argument is not None:
        chosen = argument
    elif os.environ.get(ENV_CACHE_DIR):
        chosen = Path(os.environ[ENV_CACHE_DIR])
    else:
        chosen = project / DEFAULT_CACHE_DIR

    return chosen.expanduser().resolve()


class Arguments(Namespace):
    manifest: Path
    cache_dir: Path | None
    set: list[str]
    unset: list[str]
    jobs: int
    download_jobs: int
    command: str | None
    names: list[str]
    all: bool
    purge: bool
    dry_run: bool


@dataclass(frozen=True)
class Context:
    project: Path
    manifest: Path
    cache: Cache
    installer: Installer
    selected: list[Dependency]
    settings: dict[str, str]


def build_context(args: Arguments, *, persist_settings: bool) -> Context:
    project = Path.cwd().resolve()
    manifest = args.manifest.resolve()
    root_manifest = parse_manifest(manifest)

    cache = Cache(resolve_cache_dir(args.cache_dir, project))
    cache.ensure()

    protected_paths = (cache.root,)
    state_path = cache.state_path(manifest)
    state = read_installations(state_path)
    settings = dict(state.variables)

    # Validate CLI syntax before merging it with saved assignments.
    variables(args.set, root_manifest.vars)
    for name in args.unset:
        if not valid_setting_name(name) or name in HOST_SETTINGS:
            raise ValueError(f"Invalid --unset variable: {name!r}")

    for name in args.unset:
        settings.pop(name, None)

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

    installer = Installer(project, state_path, cache, manifest, state, protected_paths)

    if persist_settings:
        state.variables = settings
        installer.save()

    return Context(project, manifest, cache, installer, selected, settings)


def run_sync(context: Context, download_jobs: int, extract_jobs: int) -> int:
    installer = context.installer
    pending: list[Job] = []
    failures: list[tuple[str, BaseException]] = []

    for dependency in context.selected:
        job = installer.job_for(dependency)
        installer.recover(job)

        if installer.is_installed(job):
            print(f"Already installed {job.destination}", flush=True)
        else:
            pending.append(job)

    if pending:
        transport = HTTPTransport(retries=DOWNLOAD_RETRIES)
        log_lock = threading.Lock()

        def log(message: str) -> None:
            with log_lock:
                print(message, flush=True)

        with (
            Client(
                follow_redirects=True,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
                transport=transport,
            ) as client,
            ThreadPoolExecutor(download_jobs, "download") as downloads,
            ThreadPoolExecutor(extract_jobs, "extract") as extractions,
        ):
            fetcher = Fetcher(context.cache, client, log)

            try:
                fetching: dict[Future[Path], Job] = {
                    downloads.submit(fetcher.fetch, job.dependency.remote): job
                    for job in pending
                }
                installing: dict[Future[None], Job] = {}

                # Extraction of one package overlaps downloads of the others.
                for future in as_completed(fetching):
                    job = fetching[future]

                    try:
                        archive = future.result()
                    except Exception as error:  # noqa: BLE001 - report each failed worker and continue
                        failures.append((job.label, error))
                        continue

                    installing[
                        extractions.submit(installer.install, job, archive, log)
                    ] = job

                for future in as_completed(installing):
                    try:
                        future.result()
                    except Exception as error:  # noqa: BLE001 - report each failed worker and continue
                        failures.append((installing[future].label, error))
            except BaseException:
                downloads.shutdown(wait=False, cancel_futures=True)
                extractions.shutdown(wait=False, cancel_futures=True)
                raise

    keep = {
        str(dependency.resolve_destination(context.project, installer.protected_paths))
        for dependency in context.selected
    }
    installer.prune_records(keep)

    for label, error in failures:
        print(f"{TOOL_NAME}: error: {label}: {error}", file=sys.stderr)

    return EXIT_FAILURE if failures else 0


def run_status(context: Context) -> int:
    installer = context.installer

    for dependency in context.selected:
        job = installer.job_for(dependency)
        record = installer.state.packages.get(job.key)
        remote_type = dependency.remote.type
        present = (
            job.destination.is_file()
            if remote_type is Type.FILE
            else job.destination.is_dir()
        )

        if record is not None and record.recovery_required:
            condition = "interrupted"
        elif not present:
            condition = "missing"
        elif record == job.identity:
            condition = "installed"
        else:
            condition = "outdated"

        cached = (
            "cached"
            if context.cache.archive_path(dependency.remote).is_file()
            else "not cached"
        )
        relative = job.destination.relative_to(context.project).as_posix()
        print(f"{relative}: {condition}, {cached}")

    return 0


def run_remove(
    context: Context,
    names: Sequence[str],
    *,
    everything: bool,
    purge: bool,
    dry_run: bool,
    jobs: int,
) -> int:
    installer = context.installer
    by_name: dict[str, Job] = {}

    for dependency in context.selected:
        job = installer.job_for(dependency)
        by_name[job.destination.relative_to(context.project).as_posix()] = job

    if everything:
        targets = dict(by_name)
    else:
        targets = {}
        for raw in names:
            name = PurePosixPath(raw.replace("\\", "/")).as_posix()

            if name not in by_name:
                known = ", ".join(sorted(by_name)) or "(none)"
                raise ValueError(f"Unknown package {raw!r}; known packages: {known}")

            targets[name] = by_name[name]

    remaining_archives = {
        context.cache.archive_path(job.dependency.remote)
        for name, job in by_name.items()
        if name not in targets
    }

    def remove(item: tuple[str, Job]) -> str:
        name, job = item
        remove_path(job.backup)
        remove_path(job.destination)
        return name

    verb = "Would remove" if dry_run else "Removed"

    if dry_run:
        for name in targets:
            print(f"{verb} {name}")
    else:
        with ThreadPoolExecutor(jobs, COMMAND_REMOVE) as pool:
            for name in pool.map(remove, targets.items()):
                print(f"{verb} {name}", flush=True)

        installer.remove_records([job.key for job in targets.values()])

    if purge:
        for archive in sorted(
            {
                context.cache.archive_path(job.dependency.remote)
                for job in targets.values()
            }
        ):
            if archive in remaining_archives:
                continue

            if archive.exists():
                if not dry_run:
                    archive.unlink()

                print(f"{verb} cached archive {archive.name}", flush=True)

    return 0


def add_common_options(parser: ArgumentParser, *, subcommand: bool) -> None:
    # argparse must not overwrite options parsed before the subcommand.

    def default[T](value: T) -> T | str:
        return SUPPRESS if subcommand else value

    cpus = os.process_cpu_count() or 1

    parser.add_argument(
        "-m",
        "--manifest",
        type=Path,
        default=default(Path("DEPS")),
        help="dependency manifest file (default: DEPS)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=default(None),
        help=f"archive cache and state directory (default: ${ENV_CACHE_DIR} or {DEFAULT_CACHE_DIR})",
    )
    parser.add_argument(
        "--set",
        action="append",
        default=default([]),
        metavar="NAME=VALUE",
        help=f"set a target or custom variable (repeatable; saved by {COMMAND_SYNC} until overridden)",
    )
    parser.add_argument(
        "--unset",
        action="append",
        default=default([]),
        metavar="NAME",
        help=f"clear a saved variable override (repeatable; saved by {COMMAND_SYNC})",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=default(min(8, cpus)),
        metavar="N",
        help="parallel extraction/removal workers (default: min(8, CPUs))",
    )
    parser.add_argument(
        "--download-jobs",
        type=int,
        default=default(DEFAULT_DOWNLOAD_JOBS),
        metavar="N",
        help=f"parallel downloads (default: {DEFAULT_DOWNLOAD_JOBS})",
    )


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(prog=TOOL_NAME, description=__doc__)
    add_common_options(parser, subcommand=False)

    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    sync = commands.add_parser(COMMAND_SYNC, help="install or update dependencies")
    add_common_options(sync, subcommand=True)

    status = commands.add_parser(
        COMMAND_STATUS, help="show installed and cached packages"
    )
    add_common_options(status, subcommand=True)

    remove = commands.add_parser(
        COMMAND_REMOVE,
        help=f"remove installed packages so the next {COMMAND_SYNC} reinstalls them",
    )
    add_common_options(remove, subcommand=True)
    remove.add_argument(
        "names",
        nargs="*",
        metavar="PACKAGE",
        help=f"destination path(s) as listed by {COMMAND_STATUS}",
    )
    remove.add_argument("--all", action="store_true", help="remove every package")
    remove.add_argument(
        "--purge", action="store_true", help="also delete cached archives"
    )
    remove.add_argument(
        "--dry-run", action="store_true", help="show what would be removed"
    )

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv, namespace=Arguments())
    command = args.command

    if command == COMMAND_REMOVE and bool(args.names) == args.all:
        parser.error(f"{COMMAND_REMOVE} needs either PACKAGE names or --all")

    if args.jobs < 1 or args.download_jobs < 1:
        parser.error("--jobs and --download-jobs must be at least 1")

    try:
        manifest_lock: FileLock | None = None
        project_manifest = args.manifest.resolve()
        parse_manifest(project_manifest)  # fail fast before touching the cache

        cache = Cache(resolve_cache_dir(args.cache_dir, Path.cwd().resolve()))
        cache.ensure()
        manifest_lock = FileLock(cache.lock_path(project_manifest))

        with manifest_lock:
            context = build_context(args, persist_settings=command == COMMAND_SYNC)

            if command == COMMAND_SYNC:
                status = run_sync(context, args.download_jobs, args.jobs)
            elif command == COMMAND_STATUS:
                status = run_status(context)
            else:
                status = run_remove(
                    context,
                    args.names,
                    everything=args.all,
                    purge=args.purge,
                    dry_run=args.dry_run,
                    jobs=args.jobs,
                )

        if status:
            sys.exit(status)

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
        parser.exit(EXIT_FAILURE, f"{TOOL_NAME}: error: {error}\n")


if __name__ == "__main__":
    main()
