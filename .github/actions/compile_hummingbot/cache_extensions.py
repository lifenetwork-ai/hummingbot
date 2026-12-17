"""Fingerprint the toolchain and validate cached native extensions for CI."""

import argparse
import hashlib
import importlib.metadata
import json
import os
import shlex
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path


def package_markers():
    # Cython derives dotted module names from marker paths, independent of their contents.
    return sorted(path.as_posix() for path in Path("hummingbot").rglob("__init__.*")
                  if path.suffix in {".py", ".pyx", ".pxd"} and path.is_file())


def fingerprint():
    environment = {name: os.environ.get(name) for name in (
        "ImageOS", "ImageVersion", "CC", "CXX", "CFLAGS", "CPPFLAGS", "CXXFLAGS", "LDFLAGS",
        "LDSHARED", "AR", "ARFLAGS", "CPATH", "CPLUS_INCLUDE_PATH", "LIBRARY_PATH", "LD_LIBRARY_PATH",
        "CONDA_BUILD_SYSROOT", "SDKROOT", "WITHOUT_CYTHON_OPTIMIZATIONS", "DEV_MODE",
    )}
    config = {name: sysconfig.get_config_var(name) for name in (
        "SOABI", "EXT_SUFFIX", "CC", "CXX", "LDSHARED", "CFLAGS", "CCSHARED", "LDFLAGS", "HOST_GNU_TYPE",
    )}
    compilers = [
        subprocess.check_output([*shlex.split(environment[name] or config[name]), "--version"], text=True)
        for name in ("CC", "CXX")
    ]
    # Record actual builds, including transitive packages resolved from the environment file.
    conda = subprocess.check_output(
        ["conda", "list", "--explicit", "--prefix", sys.prefix], text=True,
    ).splitlines()
    packages = sorted((dist.metadata["Name"], dist.version) for dist in importlib.metadata.distributions())
    inputs = (
        sys.version, sysconfig.get_platform(), environment, config, compilers, packages, package_markers(),
        sorted(line for line in conda if line and not line.startswith("#")),
    )
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def extension_paths():
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    return sorted(source.with_suffix(suffix) for source in Path("hummingbot").rglob("*.pyx"))


def digest(path):
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Incomplete extension {path.name}")
    with path.open("rb") as contents:
        return hashlib.file_digest(contents, "sha256").hexdigest()


def manifest(root, extensions):
    return {"packages": package_markers(), "extensions": {path.as_posix(): digest(root / path) for path in extensions}}


def write_bundle(bundle, extensions):
    contents = manifest(Path.cwd(), extensions)
    if bundle.exists():
        shutil.rmtree(bundle)
    for path in extensions:
        target = bundle / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    (bundle / "extensions.json").write_text(json.dumps(contents))


def restore_bundle(bundle, extensions):
    contents = json.loads((bundle / "extensions.json").read_text())
    expected = manifest(bundle, extensions)
    if contents != expected:
        raise ValueError("Extension manifest does not match restored files")
    # Check the complete archive before applying any files. Remove any partial
    # copies if writing fails so the fallback rebuilds all affected extensions.
    copied = []
    try:
        for path in extensions:
            copied.append(path)
            shutil.copy2(bundle / path, path)
    except OSError:
        for path in copied:
            path.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fingerprint", "stage", "restore"))
    parser.add_argument("bundle", type=Path, nargs="?")
    args = parser.parse_args()
    if args.mode == "fingerprint":
        print(fingerprint())
        return
    try:
        extensions = extension_paths()
        if not extensions:
            raise ValueError("No Cython extensions were found")
        if args.mode == "stage":
            write_bundle(args.bundle, extensions)
        else:
            restore_bundle(args.bundle, extensions)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Cython extension cache unavailable: {error}") from None


if __name__ == "__main__":
    main()
