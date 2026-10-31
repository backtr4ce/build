"""Unpack an archive into a destination directory."""

import argparse
import hashlib
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

STAMP = ".stamp"


def archive_state(archive: Path, strip_components: int) -> str:
    digest = hashlib.sha256()
    with archive.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return f"{digest.hexdigest()} {strip_components}\n"


def check_member_name(name: str) -> None:
    posix = PurePosixPath(name.replace("\\", "/"))
    windows = PureWindowsPath(name)
    if posix.is_absolute() or windows.drive or windows.root or ".." in posix.parts:
        raise ValueError(f"unsafe archive member path {name!r}")


def extract_tar(archive: Path, destination: Path) -> None:
    if not hasattr(tarfile, "data_filter"):
        raise ValueError(
            "this Python lacks tarfile extraction filters; use Python 3.12 or newer"
        )

    with tarfile.open(archive, "r:*") as tar:
        tar.extractall(destination, filter="data")


def extract_zip(archive: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive) as zip_file:
        for info in zip_file.infolist():
            check_member_name(info.filename)

        for info in zip_file.infolist():
            path = zip_file.extract(info, destination)
            mode = info.external_attr >> 16
            if not info.is_dir() and stat.S_ISREG(mode):
                Path(path).chmod(stat.S_IMODE(mode))


def strip(source: Path, destination: Path, components: int) -> None:
    roots = [source]
    for _ in range(components):
        roots = [
            entry
            for root in roots
            for entry in root.iterdir()
            if entry.is_dir() and not entry.is_symlink()
        ]

    destination.mkdir()
    for root in roots:
        for entry in root.iterdir():
            target = destination / entry.name
            if target.exists() or target.is_symlink():
                raise ValueError(
                    f"stripping {components} components produces duplicate entry {entry.name!r}"
                )
            entry.rename(target)


def unpack(archive: Path, output_dir: Path, strip_components: int, state: str) -> None:
    if zipfile.is_zipfile(archive):
        extract = extract_zip
    elif tarfile.is_tarfile(archive):
        extract = extract_tar
    else:
        raise ValueError(f"unsupported archive format: {archive}")

    parent = output_dir.absolute().parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output_dir.name}.", dir=parent))
    backup = staging / "previous"
    committed = False
    try:
        extracted = staging / "extracted"
        extracted.mkdir()
        extract(archive, extracted)

        result = staging / "result"
        strip(extracted, result, strip_components)
        if not any(result.iterdir()):
            raise ValueError(
                f"{archive} has no entries after stripping {strip_components} components"
            )

        stamp = result / STAMP
        if stamp.exists() or stamp.is_symlink():
            raise ValueError(f"archive contains reserved entry {STAMP!r}")
        with stamp.open("w", encoding="utf-8") as file:
            file.write(state)

        if output_dir.is_dir():
            output_dir.replace(backup)
        try:
            result.replace(output_dir)
            committed = True
        except OSError:
            if backup.exists():
                backup.replace(output_dir)
            raise
    finally:
        if committed or not backup.exists():
            shutil.rmtree(staging, ignore_errors=True)


def main(archive: Path, output_dir: Path, strip_components: int) -> int:
    try:
        if strip_components < 0:
            raise ValueError(
                f"strip components must not be negative: {strip_components}"
            )

        if output_dir.is_symlink() or (output_dir.exists() and not output_dir.is_dir()):
            raise ValueError(
                f"output directory {output_dir} exists and is not a directory"
            )

        state = archive_state(archive, strip_components)
        if output_dir.is_dir():
            stamp = output_dir / STAMP
            if stamp.is_file():
                with stamp.open(encoding="utf-8") as file:
                    if file.read() == state:
                        return 0

        unpack(archive, output_dir, strip_components, state)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"unpack: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--strip-components", type=int, default=0)
    options = parser.parse_args()

    sys.exit(main(options.archive, options.output_dir, options.strip_components))
