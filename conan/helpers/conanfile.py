from asset import Asset  # noqa: F401

from conan import ConanFile


class BuildHelpers(ConanFile):
    name = "build_helpers"
    version = "0.0.0"

    package_type = "python-require"
    exports = "asset.py"
    package_id_python_mode = "full_mode"

    virtualbuildenv = False
    virtualrunenv = False
