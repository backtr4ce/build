"""Download a file and verify its SHA-256 hash."""

import argparse
import hashlib
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ALLOWED_SCHEMES = ("http", "https", "file")
CHUNK_SIZE = 1024 * 1024
TIMEOUT_SECONDS = 60
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(url: str, sha256: str, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)

    temporary = None
    try:
        digest = hashlib.sha256()
        with tempfile.NamedTemporaryFile(
            prefix=f".{output.name}.", suffix=".tmp", dir=output.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as response:
                while chunk := response.read(CHUNK_SIZE):
                    digest.update(chunk)
                    file.write(chunk)

        actual = digest.hexdigest()
        if actual != sha256:
            raise ValueError(
                f"sha256 mismatch for {url}:\nexpected {sha256}\nactual   {actual}"
            )

        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(url: str, sha256: str, output: Path) -> int:
    try:
        sha256 = sha256.lower()
        if not SHA256_PATTERN.fullmatch(sha256):
            raise ValueError(f"invalid sha256 {sha256!r}: expected 64 hex digits")

        scheme = urllib.parse.urlparse(url).scheme.lower()
        if scheme not in ALLOWED_SCHEMES:
            raise ValueError(
                f"unsupported URL scheme {scheme!r} in {url}: "
                f"expected one of {', '.join(ALLOWED_SCHEMES)}"
            )

        if output.is_file() and file_sha256(output) == sha256:
            return 0

        fetch(url, sha256, output)
    except urllib.error.URLError as error:
        print(f"download: cannot fetch {url}: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"download: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()

    sys.exit(main(options.url, options.sha256, options.output))
