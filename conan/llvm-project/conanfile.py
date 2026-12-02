from pathlib import Path

from conan.tools.files import get, rmdir, save

from conan import ConanFile

HELPERS = "build_helpers"
BUILD_DIR = Path("source")
MARKER = BUILD_DIR / ".sha256"

LLVM_VERSION = "23.1.6"
LLVM_SHA256 = "d3b86ab29cfb4445a6652e5c2642ccc75e04e38084dde3701d323320f35a31da"
DISTRIBUTION = (
    f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{LLVM_VERSION}"
)


class LlvmProject(ConanFile):
    name = "llvm-project"
    version = LLVM_VERSION
    settings = ("os", "arch")

    virtualbuildenv = False
    virtualrunenv = False

    python_requires = f"{HELPERS}/0.0.0"

    def _marker_matches(self, sha256: str) -> bool:
        return MARKER.is_file() and MARKER.read_text("utf8") == sha256

    def source(self) -> None:
        if self._marker_matches(LLVM_SHA256):
            self.output.info("LLVM project is already downloaded")
            return

        rmdir(self, str(BUILD_DIR))

        get(
            self,
            url=f"{DISTRIBUTION}/llvm-project-{LLVM_VERSION}.src.tar.xz",
            sha256=LLVM_SHA256,
            destination=str(BUILD_DIR),
            strip_root=True,
        )

        save(self, str(MARKER), LLVM_SHA256)
