"""Run a Cargo build.rs executable and write emitted rustc flags to a response file."""

import argparse
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class BuildScriptJob:
    binary: str
    script: Path
    manifest_dir: Path
    out_dir: Path
    output: Path
    host: str
    target: str
    features: Sequence[str]
    is_debug: bool

    def validate(self) -> None:
        if not self.script.is_file():
            raise ValueError(f"build script executable {self.script} does not exist")

        if not self.manifest_dir.is_dir():
            raise ValueError(f"manifest directory {self.manifest_dir} does not exist")

        if not self.out_dir.parent.is_dir():
            raise ValueError(
                f"out_dir parent directory {self.out_dir.parent} does not exist"
            )

        if not self.output.parent.is_dir():
            raise ValueError(
                f"output parent directory {self.output.parent} does not exist"
            )

        if not self.host:
            raise ValueError("host triple must not be empty")

        if not self.target:
            raise ValueError("target triple must not be empty")

        if any(not feature for feature in self.features):
            raise ValueError("feature name must not be empty")

    def build_environment(self, cfg_env: dict[str, str]) -> dict[str, str]:
        env = os.environ.copy()
        env.update(cfg_env)
        env["RUSTC"] = self.binary
        env["OUT_DIR"] = str(self.out_dir.resolve())
        env["CARGO_MANIFEST_DIR"] = str(self.manifest_dir.resolve())
        env["HOST"] = self.host
        env["TARGET"] = self.target
        env["DEBUG"] = "true" if self.is_debug else "false"
        env["PROFILE"] = "debug" if self.is_debug else "release"
        env["OPT_LEVEL"] = "0" if self.is_debug else "3"
        env["NUM_JOBS"] = str(os.cpu_count() or 1)

        for feature in self.features:
            normalized = feature.upper().replace("-", "_")
            env[f"CARGO_FEATURE_{normalized}"] = "1"

        return env


def query_target_cfgs(binary: str, target: str) -> dict[str, str]:
    """Query rustc --print=cfg for a target and return CARGO_CFG_* variables.

    Raises:
        ValueError: If rustc fails to print the target configuration.
    """
    command: list[str] = [binary, "--print=cfg", f"--target={target}"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
        raise ValueError(
            f"{shlex.join(command)} failed (exit {result.returncode}):\n{detail}"
        )

    grouped: dict[str, list[str]] = {}
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if "=" in line:
            key, value = line.split("=", 1)
            if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            grouped.setdefault(key, []).append(value)
        else:
            grouped.setdefault(line, [])

    return {
        f"CARGO_CFG_{key.upper()}": ",".join(values) for key, values in grouped.items()
    }


def parse_build_output(stdout: str) -> list[str]:
    """Parse Cargo build script stdout directives into rustc CLI flags."""
    flags: list[str] = []

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("cargo::"):
            directive = line[len("cargo::") :]
        elif line.startswith("cargo:"):
            directive = line[len("cargo:") :]
        else:
            continue

        if "=" not in directive:
            continue

        key, value = directive.split("=", 1)
        if key == "rustc-cfg":
            flags.append(f"--cfg={value}")
        elif key == "rustc-check-cfg":
            flags.append(f"--check-cfg={value}")
        elif key == "rustc-flags":
            flags.extend(shlex.split(value))
        elif key == "rustc-link-lib":
            flags.append(f"-l{value}")
        elif key == "rustc-link-search":
            flags.append(f"-L{value}")
        elif key in ("rustc-link-arg", "rustc-link-arg-bins"):
            flags.append(f"-Clink-arg={value}")

    return flags


def main(job: BuildScriptJob) -> int:
    try:
        job.validate()
        cfg_env = query_target_cfgs(job.binary, job.target)

        job.out_dir.mkdir(parents=True, exist_ok=True)
        env = job.build_environment(cfg_env)

        command = [str(job.script.resolve())]
        result = subprocess.run(
            command,
            cwd=job.manifest_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
            print(
                f"build_script: {shlex.join(command)} failed (exit {result.returncode}):\n{detail}",
                file=sys.stderr,
            )
            return 1

        flags = parse_build_output(result.stdout)
        with job.output.open("w", encoding="utf-8") as file:
            if flags:
                file.write("\n".join(flags) + "\n")

    except (OSError, ValueError) as error:
        print(f"build_script: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="rustc")
    parser.add_argument("--script", type=Path, required=True)
    parser.add_argument("--manifest-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--feature", action="append", default=[])
    parser.add_argument("--debug", action="store_true")
    options = parser.parse_args()

    sys.exit(
        main(
            BuildScriptJob(
                binary=options.binary,
                script=options.script,
                manifest_dir=options.manifest_dir,
                out_dir=options.out_dir,
                output=options.output,
                host=options.host,
                target=options.target,
                features=options.feature,
                is_debug=options.debug,
            )
        )
    )
