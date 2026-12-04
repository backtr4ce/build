from pathlib import Path
from typing import Any, cast

from conan import ConanFile
from conan.internal.graph.python_requires import PyRequires
from conan.internal.model.settings import Settings

HELPERS = "build_helpers"
BUILD_DIR = Path("built")

LLVM_VERSION = "23.1.6-1"


class LlvmTools(ConanFile):
    name = "llvm-tools"
    version = LLVM_VERSION
    settings = ("os", "arch")

    virtualbuildenv = False
    virtualrunenv = False

    python_requires = f"{HELPERS}/0.0.0"

    def _get_asset(self) -> Any:
        helpers = cast(PyRequires, self.python_requires)
        return helpers[HELPERS].module.Asset

    def _get_binary(self) -> Any:
        helpers = cast(PyRequires, self.python_requires)
        return helpers[HELPERS].module.Binary

    def _get_distribution_url(self) -> str:
        helpers = cast(PyRequires, self.python_requires)

        fn = helpers[HELPERS].module.github_release_url
        return fn("hermeticbuild", "hermetic-llvm", f"llvm-{LLVM_VERSION}")

    def build(self) -> None:
        settings = cast(Settings, self.settings)

        Asset = self._get_asset()
        asset = Asset.select(self.name, self, str(settings.os), str(settings.arch))

        Binary = self._get_binary()
        Binary(
            url=f"{self._get_distribution_url()}/{asset.name}",
            sha256=asset.sha256,
        ).build(self, BUILD_DIR)
