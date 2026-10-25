import argparse
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile
from pathlib import PurePosixPath, PureWindowsPath


def check_member_name(name: str) -> None:
    posix = PurePosixPath(name.replace("\\", "/"))
    windows = PureWindowsPath(name)
    if posix.is_absolute() or windows.drive or windows.root or ".." in posix.parts:
        raise ValueError(f"unsafe archive member path {name!r}")


def extract_tar(archive: str, destination: str) -> None:
    if not hasattr(tarfile, "data_filter"):
        raise ValueError("this Python lacks tarfile extraction filters; use Python 3.12 or newer")

    with tarfile.open(archive, "r:*") as tar:
        tar.extractall(destination, filter="data")


def extract_zip(archive: str, destination: str) -> None:
    with zipfile.ZipFile(archive) as zip_file:
        for info in zip_file.infolist():
            check_member_name(info.filename)

        for info in zip_file.infolist():
            path = zip_file.extract(info, destination)
            mode = info.external_attr >> 16
            if not info.is_dir() and stat.S_ISREG(mode):
                os.chmod(path, stat.S_IMODE(mode))


def strip(source: str, destination: str, components: int) -> None:
    roots = [source]
    for _ in range(components):
        roots = [
            entry.path
            for root in roots
            for entry in os.scandir(root)
            if entry.is_dir(follow_symlinks=False)
        ]

    os.mkdir(destination)
    for root in roots:
        for name in os.listdir(root):
            target = os.path.join(destination, name)
            if os.path.lexists(target):
                raise ValueError(f"stripping {components} components produces duplicate entry {name!r}")
            os.rename(os.path.join(root, name), target)


def unpack(archive: str, output_dir: str, strip_components: int) -> None:
    if zipfile.is_zipfile(archive):
        extract = extract_zip
    elif tarfile.is_tarfile(archive):
        extract = extract_tar
    else:
        raise ValueError(f"unsupported archive format: {archive}")

    parent = os.path.dirname(os.path.abspath(output_dir))
    os.makedirs(parent, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=f".{os.path.basename(output_dir)}.", dir=parent)
    try:
        extracted = os.path.join(staging, "extracted")
        os.mkdir(extracted)
        extract(archive, extracted)

        result = os.path.join(staging, "result")
        strip(extracted, result, strip_components)
        if not os.listdir(result):
            raise ValueError(f"{archive} has no entries after stripping {strip_components} components")

        if os.path.isdir(output_dir):
            os.rmdir(output_dir)
        os.replace(result, output_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main(archive: str, output_dir: str, strip_components: int) -> int:
    try:
        if strip_components < 0:
            raise ValueError(f"strip components must not be negative: {strip_components}")

        if os.path.lexists(output_dir) and not os.path.isdir(output_dir):
            raise ValueError(f"output directory {output_dir} exists and is not a directory")

        if os.path.isdir(output_dir) and os.listdir(output_dir):
            return 0

        unpack(archive, output_dir, strip_components)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"unpack: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--strip-components", type=int, default=0)
    options = parser.parse_args()

    sys.exit(main(options.archive, options.output_dir, options.strip_components))
