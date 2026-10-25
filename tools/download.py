import argparse
import hashlib
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

_ALLOWED_SCHEMES = ("http", "https", "file")
_CHUNK_SIZE = 1024 * 1024
_TIMEOUT_SECONDS = 60


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(url: str, sha256: str, output: str) -> None:
    directory = os.path.dirname(output) or "."
    os.makedirs(directory, exist_ok=True)

    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(output)}.", suffix=".tmp", dir=directory
    )
    try:
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "wb") as file:
            with urllib.request.urlopen(url, timeout=_TIMEOUT_SECONDS) as response:
                while chunk := response.read(_CHUNK_SIZE):
                    digest.update(chunk)
                    file.write(chunk)

        actual = digest.hexdigest()
        if actual != sha256:
            raise ValueError(
                f"sha256 mismatch for {url}:\nexpected {sha256}\nactual   {actual}"
            )

        os.replace(temporary, output)
    except BaseException:
        if os.path.exists(temporary):
            os.remove(temporary)
        raise


def main(url: str, sha256: str, output: str) -> int:
    try:
        sha256 = sha256.lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError(f"invalid sha256 {sha256!r}: expected 64 hex digits")

        scheme = urllib.parse.urlparse(url).scheme.lower()
        if scheme not in _ALLOWED_SCHEMES:
            raise ValueError(
                f"unsupported URL scheme {scheme!r} in {url}: "
                f"expected one of {', '.join(_ALLOWED_SCHEMES)}"
            )

        if os.path.isfile(output) and file_sha256(output) == sha256:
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
    parser.add_argument("--output", required=True)
    options = parser.parse_args()

    sys.exit(main(options.url, options.sha256, options.output))
