from pathlib import Path
from typing import Any, cast

from conan.internal.graph.python_requires import PyRequires
from conan.internal.model.settings import Settings
from conan.tools.files import get, rmdir, save

from conan import ConanFile

HELPERS = "build_helpers"
BUILD_DIR = Path("source")
MARKER = BUILD_DIR / ".sha256"

LLVM_COMMIT = "992a406ada11641900ef69e0de6dcc8cb20ec52b"
LLVM_COMMIT_SHA256 = "5af263f810cac2b2d8e9c2105ad234c7d3ddd1b52cd2eb5292818681239acf88"
DISTRIBUTION = "https://github.com/llvm/llvm-project/archive"


class LlvmProject(ConanFile):
    name = "llvm-project"
    version = LLVM_COMMIT
    settings = "os", "arch"

    virtualbuildenv = False
    virtualrunenv = False

    python_requires = f"{HELPERS}/0.0.0"

    def _marker_matches(self, sha256: str) -> bool:
        return MARKER.is_file() and MARKER.read_text("utf8") == sha256

    def source(self) -> None:
        if self._marker_matches(LLVM_COMMIT_SHA256):
            self.output.info("LLVM project is already downloaded")
            return

        rmdir(self, str(BUILD_DIR))

        get(
            self,
            url=f"{DISTRIBUTION}/LLVM_COMMIT.tar.gz",
            sha256=LLVM_COMMIT_SHA256,
            destination=str(BUILD_DIR),
            strip_root=True,
        )

        save(self, str(MARKER), LLVM_COMMIT_SHA256)
