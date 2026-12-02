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
LLVM_COMMIT_SHA256 = "f0c7e1d8a2b9f3e5c4d6e7f8a9b0c1d2e3f4g5h6i7j8k9l0m1n2o3p4q5r6s7t8u"
DISTRIBUTION = "https://github.com/llvm/llvm-project.git"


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
            url=DISTRIBUTION,
            sha256=LLVM_COMMIT_SHA256,
            destination=str(BUILD_DIR),
        )

        save(self, str(MARKER), LLVM_COMMIT_SHA256)
