"""Run bindgen with GN's arguments and check the generated outputs."""

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class BindgenJob:
    binary: str
    libclang_path: str | None

    header: str
    flags: Sequence[str]

    output: str
    depfile: str
    wrapper: str | None

    def validate(self) -> list[Path]:
        if not self.binary or shutil.which(self.binary) is None:
            raise ValueError(f"bindgen executable {self.binary!r} was not found")
        if self.libclang_path is not None and not Path(self.libclang_path).exists():
            raise ValueError(f"libclang path {self.libclang_path!r} does not exist")

        header = Path(self.header)
        if not header.is_file():
            raise ValueError(f"header {header} does not exist")
        if "--" not in self.flags:
            raise ValueError("use -- to separate bindgen and Clang flags")

        outputs = [Path(self.output), Path(self.depfile)]
        if self.wrapper is not None:
            wrapper = Path(self.wrapper)
            if wrapper.suffix != ".c":
                raise ValueError("the wrapper output must have a .c extension")
            outputs.append(wrapper)

        if any(path.is_dir() for path in outputs):
            raise ValueError("outputs must be files")
        if len({path.resolve() for path in [*outputs, header]}) != len(outputs) + 1:
            raise ValueError("input and output paths must be distinct")

        return outputs

    def command(self) -> list[str]:
        command = [
            self.binary,
            self.header,
            "--output",
            self.output,
            "--depfile",
            self.depfile,
        ]

        if self.wrapper is not None:
            command += [
                "--experimental",
                "--wrap-static-fns",
                "--wrap-static-fns-path",
                self.wrapper,
            ]

        return command + list(self.flags)


def generate(job: BindgenJob, outputs: Sequence[Path]) -> None:
    """Run bindgen and remove incomplete outputs on failure."""
    env = os.environ.copy()
    if job.libclang_path is not None:
        env["LIBCLANG_PATH"] = job.libclang_path

    for path in outputs:
        path.parent.mkdir(parents=True, exist_ok=True)

    if job.wrapper is not None:
        # Bindgen skips the C file if no static functions match the filters.
        Path(job.wrapper).unlink(missing_ok=True)

    try:
        subprocess.run(job.command(), env=env, check=True)
        for path in outputs:
            if not path.is_file():
                raise ValueError(f"bindgen did not generate {path}")
    except (OSError, subprocess.CalledProcessError, ValueError):
        for path in outputs:
            path.unlink(missing_ok=True)
        raise


def main(job: BindgenJob) -> int:
    try:
        outputs = job.validate()
        generate(job, outputs)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f"bindgen: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="bindgen")
    parser.add_argument("--libclang-path")

    parser.add_argument("--header", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--depfile", required=True)
    parser.add_argument("--wrap-static-fns")

    parser.add_argument("flags", nargs=argparse.REMAINDER)
    options = parser.parse_args()

    flags = options.flags
    if flags and flags[0] == "--":
        flags = flags[1:]

    sys.exit(
        main(
            BindgenJob(
                binary=options.binary,
                libclang_path=options.libclang_path,
                header=options.header,
                flags=flags,
                output=options.output,
                depfile=options.depfile,
                wrapper=options.wrap_static_fns,
            )
        )
    )
