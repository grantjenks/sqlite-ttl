"""Build a loadable SQLite extension, not a CPython extension."""
import os
from pathlib import Path
import shlex
import subprocess
import sys
import sysconfig

from setuptools import Distribution, setup
from setuptools.command.build_py import build_py
from setuptools.command.bdist_wheel import bdist_wheel


ROOT = Path(__file__).resolve().parent


def native_name():
    if sys.platform == "darwin":
        return "sqlite-ttl.dylib"
    if sys.platform.startswith("linux"):
        return "sqlite-ttl.so"
    raise RuntimeError("sqlite3ttl currently builds on macOS and Linux only")


class NativeDistribution(Distribution):
    # The wheel contains platform-specific executable code, even though it
    # does not contain a CPython extension module.
    def has_ext_modules(self):
        return True


class BuildPy(build_py):
    def run(self):
        super().run()
        output = Path(self.build_lib) / "sqlite3ttl" / native_name()
        output.parent.mkdir(parents=True, exist_ok=True)
        cc = shlex.split(os.environ.get("CC", sysconfig.get_config_var("CC") or "cc"))
        cppflags = shlex.split(os.environ.get("CPPFLAGS", ""))
        cflags = shlex.split(os.environ.get("CFLAGS", "-O2"))
        ldflags = shlex.split(os.environ.get("LDFLAGS", ""))
        shared = "-dynamiclib" if sys.platform == "darwin" else "-shared"
        command = (
            cc + ["-I" + str(ROOT / "vendor"), "-std=c11", "-fPIC", "-pthread"]
            + cppflags + cflags + [shared, str(ROOT / "sqlite_ttl.c")]
            + ldflags + ["-o", str(output)]
        )
        environment = os.environ.copy()
        if sys.platform == "darwin":
            target = sysconfig.get_config_var("MACOSX_DEPLOYMENT_TARGET")
            if target:
                environment.setdefault("MACOSX_DEPLOYMENT_TARGET", target)
        subprocess.run(command, check=True, env=environment)

    def get_outputs(self, include_bytecode=1):
        return super().get_outputs(include_bytecode) + [
            str(Path(self.build_lib) / "sqlite3ttl" / native_name())
        ]


class PlatformWheel(bdist_wheel):
    def get_tag(self):
        # Use the host platform tag (including architecture and deployment
        # target), but not a CPython ABI: the binary uses SQLite's C API.
        _, _, platform = super().get_tag()
        return "py3", "none", platform


setup(distclass=NativeDistribution, cmdclass={"build_py": BuildPy, "bdist_wheel": PlatformWheel})
