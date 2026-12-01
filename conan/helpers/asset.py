from dataclasses import dataclass

from conan.errors import ConanException

from conan import ConanFile


@dataclass(frozen=True)
class Asset:
    name: str
    sha256: str

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> "Asset":
        return cls(name=data["name"], sha256=data["sha256"])

    @classmethod
    def select(cls, key: str, ctx: ConanFile, os: str, cpu: str) -> "Asset":
        assert ctx.conan_data is not None

        try:
            raw = ctx.conan_data[key][cpu][os.lower()]
            return cls.from_dict(raw)
        except KeyError as error:
            raise ConanException(
                f"No {key} support for target {os}-{cpu} added yet"
            ) from error
