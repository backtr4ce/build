"""Prints pkg-config compiler and linker flags as JSON."""

import argparse
import json
import shlex
import subprocess
import sys
from collections.abc import Sequence


def run(binary: str, arguments: Sequence[str]) -> str:
    command: list[str] = [binary, *arguments]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
        raise ValueError(
            f"{shlex.join(command)} failed (exit {result.returncode}):\n{detail}"
        )
    return result.stdout


def main(binary: str, packages: list[str], ignore_libs: bool) -> int:
    try:
        for package in packages:
            if not package or package.startswith("-"):
                raise ValueError(f"invalid package name {package!r}")

        run(binary, ["--print-errors", "--exists", "--", *packages])

        cflags_output = run(binary, ["--cflags", "--", *packages])
        cflags = shlex.split(cflags_output)

        if ignore_libs:
            ldflags = []
        else:
            libs_output = run(binary, ["--libs", "--", *packages])
            ldflags = shlex.split(libs_output)

        result = {
            "cflags": cflags,
            "ldflags": ldflags,
        }
        print(json.dumps(result))
    except (OSError, ValueError, UnicodeError) as error:
        print(f"pkg_config: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="pkgconf")
    parser.add_argument("--package", action="append", required=True)
    parser.add_argument("--ignore-libs", action="store_true")
    options = parser.parse_args()

    sys.exit(main(options.binary, options.package, options.ignore_libs))
