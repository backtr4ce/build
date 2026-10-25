import argparse
import subprocess
import sys


def main(ninja_bin: str, build_dir: str, output: str, targets: list[str]) -> int:
    tool = "compdb-targets" if targets else "compdb"

    try:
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

        with open(output, "wb") as f:
            f.write(result.stdout)

    except OSError as error:
        print(f"compile_db: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--build-dir", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--targets", nargs="*", required=True)
    args = parser.parse_args()

    sys.exit(main(args.binary, args.build_dir, args.output, args.targets))