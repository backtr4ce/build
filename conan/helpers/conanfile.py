from asset import Asset  # noqa: F401
from binary import Binary, github_release_url  # noqa: F401
from conan import ConanFile
from repository import Repository, freedesktop_repo_url  # noqa: F401


class BuildHelpers(ConanFile):
    name = "build_helpers"
    version = "0.0.0"

    package_type = "python-require"
    exports = ("asset.py", "binary.py", "repository.py")
    package_id_python_mode = "full_mode"

    virtualbuildenv = False
    virtualrunenv = False
