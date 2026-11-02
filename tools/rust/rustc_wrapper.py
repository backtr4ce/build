"""Run rustc with GN-generated flags and a Rust-compatible response file."""

# Copyright 2021 The Chromium Authors
# Adapted from Chromium's rustc_wrapper.py under the BSD 3-Clause license.
# See LICENSE.chromium at the repository root.

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def split_arguments(arguments: list[str]) -> tuple[list[str], list[str], list[str]]:
    try:
        ldflags_index = arguments.index("LDFLAGS")
        rustenv_index = arguments.index("RUSTENV", ldflags_index + 1)
    except ValueError as error:
        raise ValueError("expected LDFLAGS followed by RUSTENV") from error

    return (
        arguments[:ldflags_index],
        arguments[ldflags_index + 1 : rustenv_index],
        arguments[rustenv_index + 1 :],
    )


def make_environment(entries: list[str]) -> dict[str, str]:
    environment = os.environ.copy()
    for entry in entries:
        name, separator, value = entry.partition("=")
        if not separator or not ENV_NAME.fullmatch(name):
            raise ValueError(f"invalid rustenv entry {entry!r}")
        if name in ("OUT_DIR", "SDKROOT") and value and Path(value).exists():
            value = str(Path(value).resolve())
        environment[name] = value
    return environment


def fix_windows_library(arg: str) -> str:
    if arg.startswith("-l") and arg.endswith(".lib"):
        return arg[:-4]
    if arg.endswith(".dll.lib") and (
        arg.startswith("--extern=") or ("=" in arg and not arg.startswith("-"))
    ):
        return arg[:-4]
    return arg


def read_gn_response_file(path: Path, target_windows: bool) -> list[str]:
    if not path.is_file():
        raise ValueError(f"GN response file does not exist: {path}")
    arguments = shlex.split(path.read_text(encoding="utf-8"))
    if target_windows:
        arguments = [fix_windows_library(arg) for arg in arguments]

    expanded: list[str] = []
    for arg in arguments:
        if arg.startswith("@"):
            with Path(arg[1:]).open(encoding="utf-8") as nested:
                expanded.extend(line.rstrip("\r\n") for line in nested)
        else:
            expanded.append(arg)

    if any("\n" in arg or "\r" in arg for arg in expanded):
        raise ValueError("newline in Rust response argument")
    return expanded


def write_rust_response_file(gn_rsp: Path, arguments: list[str]) -> Path:
    rust_rsp = Path(f"{gn_rsp}.rust")
    rust_rsp.write_text("\n".join(arguments) + "\n", encoding="utf-8")
    return rust_rsp


def run_rustc(
    binary: str,
    source_args: list[str],
    ldflags: list[str],
    environment: dict[str, str],
    rust_rsp: Path,
    emit: str,
    output: Path,
) -> int:
    command = [binary, *source_args]
    command.extend(f"-Clink-arg={flag}" for flag in ldflags)
    command.extend([f"@{rust_rsp}", "--emit", emit, "-o", str(output)])

    result = subprocess.run(command, env=environment, check=False)
    if result.returncode:
        print(
            f"rustc_wrapper: {shlex.join(command)} failed (exit {result.returncode})",
            file=sys.stderr,
        )
    return result.returncode


def main(
    binary: str,
    depfile: Path,
    gn_rsp: Path,
    emit: str,
    output: Path,
    target_windows: bool,
    arguments: list[str],
) -> int:
    try:
        if not shutil.which(binary):
            raise ValueError(f"Rust compiler not found: {binary}")
        if not depfile.parent.is_dir() or not output.parent.is_dir():
            raise ValueError("output directory does not exist")

        source_args, ldflags, rustenv = split_arguments(arguments)
        environment = make_environment(rustenv)
        rsp_args = read_gn_response_file(gn_rsp, target_windows)
        if target_windows:
            source_args = [fix_windows_library(arg) for arg in source_args]
        rust_rsp = write_rust_response_file(gn_rsp, rsp_args)

        result = run_rustc(
            binary, source_args, ldflags, environment, rust_rsp, emit, output
        )
        if result == 0 and not depfile.is_file():
            raise ValueError(f"rustc did not create depfile: {depfile}")
        return result
    except (OSError, ValueError) as error:
        print(f"rustc_wrapper: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--depfile", required=True, type=Path)
    parser.add_argument("--rsp", required=True, type=Path)
    parser.add_argument("--emit", required=True)
    parser.add_argument("-o", required=True, type=Path)
    parser.add_argument("--target-windows", action="store_true")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args()

    rest = options.arguments
    if rest and rest[0] == "--":
        rest = rest[1:]

    sys.exit(
        main(
            options.binary,
            options.depfile,
            options.rsp,
            options.emit,
            options.o,
            options.target_windows,
            rest,
        )
    )
