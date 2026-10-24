import argparse
import subprocess
import sys


def main(ninja_bin: str, build_dir: str, output: str, targets: list[str]) -> None:
    tool = "compdb-targets" if targets else "compdb"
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
        check=True,
        stdout=subprocess.PIPE,
    )

    with open(output, "wb") as f:
        f.write(result.stdout)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--build-dir", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--targets", nargs="*", required=True)
    args = parser.parse_args()

    sys.exit(main(args.binary, args.build_dir, args.output, args.targets))
