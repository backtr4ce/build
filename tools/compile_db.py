import argparse
import subprocess
import sys


def main(ninja_bin: str, build_dir: str, output: str) -> None:
    result = subprocess.run(
        [
            ninja_bin,
            "-C",
            build_dir,
            "-t",
            "compdb",
            "-x",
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
    args = parser.parse_args()

    sys.exit(main(args.binary, args.build_dir, args.output))
