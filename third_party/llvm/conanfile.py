from dataclasses import dataclass
from pathlib import Path
from shutil import copyfileobj

from compression.zstd import DecompressionParameter, ZstdFile
from conan import ConanFile
from conan.errors import ConanException
from conan.tools.files import download, rmdir, save, unzip

ASSETS_KEY = "assets"
BUILD_DIR = "build"
WINDOW_LOG_MAX = 30

class LLVMBuild:
    pass

@dataclass(frozen=True)
class LLVMAsset:
    name: str
    checksum: str

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> "LLVMAsset":
        return cls(
            name=data["name"],
            checksum=data["sha256"],
        )

    @classmethod
    def select(cls, ctx: LLVMBuild, os: str, cpu: str) -> "LLVMAsset":
        try:
            raw = ctx.conan_data[ASSETS_KEY][os][cpu]
            return LLVMAsset.from_dict(raw)
        except KeyError:
            raise ConanException(f"No LLVM support for target {os}-{cpu} added yet")


class LLVMBuild(ConanFile):
    name = "llvm-build"
    version = "23.1.6"

    settings = "os", "arch"
    virtualbuildenv = False
    virtualrunenv = False

    marker = Path(f"{BUILD_DIR}/.sha256")

    DISTRIBUTION = (
        f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{version}"
    )

    def _marker_exists(self) -> bool:
        return self.marker.is_file()

    def _marker_matches(self, checksum: str) -> bool:
        return self.marker.read_text("utf8") == checksum

    def _save_marker(self, checksum: str):
        save(self, self.marker, checksum)

    def _unarchive(self, download_path: Path, destination_path: str):
        tar_path = download_path.with_suffix("")
    
        with ZstdFile(
            download_path,
            options={DecompressionParameter.window_log_max: WINDOW_LOG_MAX},
        ) as source, open(tar_path, "wb") as destination:
            copyfileobj(source, destination)
    
        unzip(self, str(tar_path), destination=destination_path, strip_root=True)
        tar_path.unlink()

    def build(self):
        os = str(self.settings.os)
        cpu = str(self.settings.arch)

        asset = LLVMAsset.select(self, os, cpu)

        if self._marker_exists():
            if self._marker_matches(asset.checksum):
                self.output.info("LLVM is already installed")
                return

            rmdir(self, BUILD_DIR)

        download_path = Path(asset.name)
        download(
            self,
            url=f"{self.DISTRIBUTION}/{asset.name}",
            filename=str(download_path),
            sha256=asset.checksum,
        )

        self._unarchive(download_path, BUILD_DIR)
        download_path.unlink()
        self._save_marker(asset.checksum)
