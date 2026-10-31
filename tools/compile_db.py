"""Write a compilation database using Ninja."""

import argparse
import subprocess
import sys
from pathlib import Path


def validate(build_dir: Path, output: Path, targets: list[str]) -> None:
    if not build_dir.is_dir():
        raise ValueError(f"build directory {build_dir} does not exist")

    output_parent = output.parent
    if not output_parent.is_dir():
        raise ValueError(f"output directory {output_parent} does not exist")

    if any(not target for target in targets):
        raise ValueError("targets must not be empty")


def main(ninja_bin: str, build_dir: Path, output: Path, targets: list[str]) -> int:
    tool = "compdb-targets" if targets else "compdb"

    try:
        validate(build_dir, output, targets)

        result = subprocess.run(
            [
                ninja_bin,
                "-C",
                build_dir,
                "-t",
                tool,
                "-x",
                *targets,
            ],
            check=False,
            capture_output=True,
        )

        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            print(
                f"compile_db: ninja failed (exit {result.returncode}):\n"
                f"{detail or 'no diagnostic'}",
                file=sys.stderr,
            )
            return 1

        with output.open("wb") as f:
            f.write(result.stdout)

    except (OSError, ValueError) as error:
        print(f"compile_db: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--targets", nargs="*", required=True)
    args = parser.parse_args()

    sys.exit(main(args.binary, args.build_dir, args.output, args.targets))
