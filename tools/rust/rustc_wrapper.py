"""Wrap rustc to convert GN response files and normalize linker arguments."""

import argparse
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

RUSTENV_BEGIN = "__GN_RUSTENV_BEGIN__"
RUSTENV_END = "__GN_RUSTENV_END__"


@dataclass(frozen=True)
class RustcInvocation:
    binary: str
    rsp: Path
    depfile: Path
    output: Path
    args: Sequence[str]

    def validate(self) -> None:
        if not self.rsp.is_file():
            raise ValueError(f"response file {self.rsp} does not exist")

        if not self.depfile.parent.is_dir():
            raise ValueError(f"depfile directory {self.depfile.parent} does not exist")

        if not self.output.parent.is_dir():
            raise ValueError(f"output directory {self.output.parent} does not exist")

        if not self.args:
            raise ValueError("rustc arguments must not be empty")


def read_rsp(
    path: Path,
    seen: set[Path],
    expanded_files: list[Path],
    is_nested: bool = False,
) -> list[str]:
    """Read a response file and recursively expand nested @file references.

    Raises:
        ValueError: If a nested response file does not exist or forms a cycle.
    """
    resolved = path.resolve()
    if resolved in seen:
        raise ValueError(f"recursive response file reference in {path}")

    if not path.is_file():
        raise ValueError(f"nested response file {path} does not exist")

    seen.add(resolved)
    with path.open("r", encoding="utf-8") as file:
        content = file.read()

    tokens = (
        [line.strip() for line in content.splitlines() if line.strip()]
        if is_nested
        else shlex.split(content)
    )

    result: list[str] = []
    for token in tokens:
        if token.startswith("@") and len(token) > 1:
            nested = Path(token[1:])
            expanded_files.append(nested)
            result.extend(read_rsp(nested, seen, expanded_files, is_nested=True))
        else:
            result.append(token)

    seen.remove(resolved)
    return result


def normalize_flags(tokens: Sequence[str]) -> list[str]:
    """Normalize GN rustflags, rustdeps, and trailing linker flags for rustc."""
    if "--" in tokens:
        separator = tokens.index("--")
        rust_tokens = list(tokens[:separator])
        ldflags = list(tokens[separator + 1 :])
    else:
        rust_tokens = list(tokens)
        ldflags = []

    is_windows_msvc = any(
        token.startswith("--target=") and "windows-msvc" in token
        for token in rust_tokens
    )

    normalized: list[str] = []
    edition_index: int | None = None
    index = 0

    while index < len(rust_tokens):
        token = rust_tokens[index]

        if token == "--edition":
            if index + 1 >= len(rust_tokens):
                raise ValueError("--edition requires a value")
            token = f"--edition={rust_tokens[index + 1]}"
            index += 1

        if token.startswith("--edition="):
            if edition_index is None:
                edition_index = len(normalized)
                normalized.append(token)
            else:
                normalized[edition_index] = token
            index += 1
            continue

        if is_windows_msvc and token == "-Clink-arg=-Bdynamic":
            index += 1
            continue

        if token.startswith("-l") and token.lower().endswith(".lib"):
            token = token[:-4]

        normalized.append(token)
        index += 1

    for flag in ldflags:
        if flag == "-pthread":
            continue
        normalized.append(f"-Clink-arg={flag}")

    return normalized


def extract_environment(tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    if tokens.count(RUSTENV_BEGIN) != 1 or tokens.count(RUSTENV_END) != 1:
        raise ValueError("response file must contain exactly one rustenv marker pair")

    begin = tokens.index(RUSTENV_BEGIN)
    end = tokens.index(RUSTENV_END)
    if end < begin:
        raise ValueError("rustenv end marker precedes its begin marker")

    entries = list(tokens[begin + 1 : end])
    for entry in entries:
        name, separator, _ = entry.partition("=")
        if separator == "" or name == "":
            raise ValueError(f"invalid environment entry {entry!r}: expected NAME=VALUE")

    flags = list(tokens[:begin]) + list(tokens[end + 1 :])
    return flags, entries


def main(invocation: RustcInvocation) -> int:
    try:
        invocation.validate()

        expanded_files: list[Path] = []
        raw_tokens = read_rsp(invocation.rsp, set(), expanded_files)
        flag_tokens, environment_entries = extract_environment(raw_tokens)
        flags = normalize_flags(flag_tokens)

        with invocation.rsp.open("w", encoding="utf-8") as file:
            if flags:
                file.write("\n".join(flags) + "\n")

        command: list[str] = [
            invocation.binary,
            f"--emit=dep-info={invocation.depfile},link",
            "-o",
            str(invocation.output),
            f"@{invocation.rsp}",
            *invocation.args,
        ]

        environment = os.environ.copy()
        for entry in environment_entries:
            name, _, value = entry.partition("=")
            environment[name] = value

        result = subprocess.run(command, check=False, env=environment)
        if result.returncode:
            return result.returncode

        if expanded_files and invocation.depfile.is_file():
            deps = " ".join(str(path) for path in expanded_files)
            with invocation.depfile.open("a", encoding="utf-8") as file:
                file.write(f"\n{invocation.output}: {deps}\n")

    except (OSError, ValueError) as error:
        print(f"rustc_wrapper: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="rustc")
    parser.add_argument("--rsp", type=Path, required=True)
    parser.add_argument("--depfile", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("rustc_args", nargs=argparse.REMAINDER)
    options = parser.parse_args()

    rustc_args = options.rustc_args
    if rustc_args and rustc_args[0] == "--":
        rustc_args = rustc_args[1:]

    sys.exit(
        main(
            RustcInvocation(
                binary=options.binary,
                rsp=options.rsp,
                depfile=options.depfile,
                output=options.output,
                args=rustc_args,
            )
        )
    )
