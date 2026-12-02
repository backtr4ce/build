from pathlib import Path

from conan.tools.files import get, rmdir, save

from conan import ConanFile

HELPERS = "build_helpers"
BUILD_DIR = Path("source")
MARKER = BUILD_DIR / ".sha256"

LLVM_VERSION = "23.1.6"
LLVM_SHA256 = "66b37a51976c46ad86f49a2304c4dfd64be971f858846dfffaa8a32632474bb8"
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
