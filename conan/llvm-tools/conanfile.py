from pathlib import Path
from typing import Any, cast

from conan.internal.graph.python_requires import PyRequires
from conan.internal.model.settings import Settings
from conan.tools.files import get, rmdir, save

from conan import ConanFile

HELPERS = "build_helpers"
BUILD_DIR = Path("built")
LLVM_VERSION = "23.1.6-1"
DISTRIBUTION = f"https://github.com/hermeticbuild/hermetic-llvm/releases/download/llvm-{LLVM_VERSION}"


class LlvmTools(ConanFile):
    name = "llvm-tools"
    version = LLVM_VERSION
    settings = "os", "arch"

    virtualbuildenv = False
    virtualrunenv = False

    python_requires = f"{HELPERS}/0.0.0"
    marker = BUILD_DIR / ".sha256"

    def _marker_exists(self) -> bool:
        return self.marker.is_file()

    def _marker_matches(self, sha256: str) -> bool:
        return self.marker.read_text("utf8") == sha256

    def _save_marker(self, sha256: str) -> None:
        save(self, str(self.marker), sha256)

    def _download(self, name: str, sha256: str) -> None:
        get(self, url=f"{DISTRIBUTION}/{name}", sha256=sha256, destination=str(BUILD_DIR), keep_permissions=True)

    # Asset is not available here so we can't type the return value
    def _get_asset(self) -> Any:
        helpers = cast(PyRequires, self.python_requires)
        return helpers[HELPERS].module.Asset

    def build(self) -> None:
        settings = cast(Settings, self.settings)

        Asset = self._get_asset()
        asset = Asset.select(self.name, self, str(settings.os), str(settings.arch))

        if self._marker_exists() and self._marker_matches(asset.sha256):
            self.output.info("LLVM tools are already installed")
            return

        rmdir(self, str(BUILD_DIR))

        get(
            self,
            url=f"{DISTRIBUTION}/{asset.name}",
            sha256=asset.sha256,
            destination=str(BUILD_DIR),
            keep_permissions=True,
        )

        self._save_marker(asset.sha256)
