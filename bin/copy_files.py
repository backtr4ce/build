"""Copy files and merge directory contents while preserving metadata."""

import argparse
import os
import shutil
import sys
from pathlib import Path


def copy_file(source: Path, output: Path) -> None:
    if output.exists() and not output.is_file():
        raise ValueError(f"output {output} exists and is not a file")

    if output.is_file() and source.stat().st_mtime_ns == output.stat().st_mtime_ns:
        return

    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, output)


def copy_directory(source: Path, output: Path) -> None:
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError(f"output {output} exists and is not a directory")

    if source.resolve() in output.resolve().parents:
        raise ValueError("output must not be inside the source directory")

    output.mkdir(parents=True, exist_ok=True)

    for entry in source.iterdir():
        destination = output / entry.name
        if entry.is_symlink():
            copy_symlink(entry, destination)
        elif entry.is_dir():
            copy_directory(entry, destination)
        else:
            copy_file(entry, destination)

    shutil.copystat(source, output)


def copy_symlink(source: Path, output: Path) -> None:
    if output.exists() and output.is_dir() and not output.is_symlink():
        raise ValueError(f"output {output} exists and is a directory")

    target = os.readlink(source)
    if output.is_symlink() and os.readlink(output) == target:
        return

    output.parent.mkdir(parents=True, exist_ok=True)
    output.unlink(missing_ok=True)
    output.symlink_to(target, target_is_directory=source.is_dir())


def main(source: Path, output: Path) -> int:
    try:
        if not source.exists() and not source.is_symlink():
            raise ValueError(f"source {source} does not exist")

        if source.resolve() == output.resolve():
            raise ValueError("source and output must be different paths")

        if source.exists() and output.exists() and source.samefile(output):
            raise ValueError("source and output must be different paths")

        if source.is_symlink():
            copy_symlink(source, output)
        elif source.is_dir():
            copy_directory(source, output)
        elif source.is_file():
            copy_file(source, output)
        else:
            raise ValueError(f"source {source} is not a file, directory, or symlink")
    except (OSError, ValueError, shutil.Error) as error:
        print(f"copy: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Copy files or merge directory contents, preserving metadata.")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()

    sys.exit(main(options.source, options.output))
