"""Apply Git patches unless they have already been applied."""

import argparse
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path


def run(
    binary: str, working_dir: Path, arguments: Sequence[str | Path]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [binary, *arguments],
        cwd=working_dir,
        capture_output=True,
        text=True,
        check=False,
    )


def diagnostic(result: subprocess.CompletedProcess[str]) -> str:
    return result.stderr.strip() or result.stdout.strip() or "no diagnostic"


def apply_patch(binary: str, working_dir: Path, patch_file: Path) -> None:
    check = run(binary, working_dir, ["apply", "--check", "--", patch_file])
    if check.returncode == 0:
        apply = run(binary, working_dir, ["apply", "--", patch_file])
        if apply.returncode != 0:
            raise ValueError(f"cannot apply {patch_file}: {diagnostic(apply)}")
        return

    reverse = run(
        binary, working_dir, ["apply", "--reverse", "--check", "--", patch_file]
    )
    if reverse.returncode == 0:
        return

    raise ValueError(
        f"cannot apply {patch_file}:\n"
        f"{shlex.join([binary, 'apply', '--check', '--', str(patch_file)])} "
        f"(exit {check.returncode}): {diagnostic(check)}\n"
        f"{shlex.join([binary, 'apply', '--reverse', '--check', '--', str(patch_file)])} "
        f"(exit {reverse.returncode}): {diagnostic(reverse)}"
    )


def main(binary: str, working_dir: Path, patch_files: list[Path]) -> int:
    try:
        if not working_dir.is_dir():
            raise ValueError(f"working directory {working_dir} does not exist")

        for patch_file in patch_files:
            if not patch_file.is_file():
                raise ValueError(f"patch file {patch_file} does not exist")

        for patch_file in patch_files:
            apply_patch(binary, working_dir, patch_file)
    except (OSError, ValueError, UnicodeError) as error:
        print(f"patch: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="git")
    parser.add_argument("--working-dir", type=Path, required=True)
    parser.add_argument("--patch", type=Path, action="append", required=True)
    options = parser.parse_args()

    sys.exit(main(options.binary, options.working_dir, options.patch))
