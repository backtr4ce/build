from dataclasses import dataclass
from pathlib import Path

from conan import ConanFile
from conan.tools.files import get, rmdir, save


def freedesktop_repo_url(user_name: str, repo_name: str, commit: str) -> str:
    return f"https://gitlab.freedesktop.org/{user_name}/{repo_name}/-/archive/{commit}.tar.gz"

@dataclass(frozen=True)
class Repository:
    url: str
    sha256: str

    def _matches_marker(self, marker: Path) -> bool:
        return marker.is_file() and marker.read_text() == self.sha256

    def _write_marker(self, conan: ConanFile, marker: Path) -> None:
        save(conan, marker, self.sha256)

    def source(self, conan: ConanFile, destination: Path) -> None:
        marker = destination / ".sha256"

        if self._matches_marker(marker):
            return

        rmdir(conan, destination)

        get(
            conan,
            url=self.url,
            sha256=self.sha256,
            destination=str(destination),
            strip_root=True
        )

        self._write_marker(conan, marker)
