"""Publish the Demo image from the native runtime matching this checkout."""
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

RUNTIME_KEY = "io.hummingbot.runtime-inputs"
PLATFORM = "linux/amd64"


def input_key(inputs):
    # Git checkouts assign new mtimes. Paths, modes, links and contents are
    # the build inputs that must agree across disposable Cloud Build workers.
    entries = []
    for path in sorted(inputs.rglob("*")):
        mode = path.lstat().st_mode
        content = ""
        if stat.S_ISLNK(mode):
            content = os.readlink(path)
        elif stat.S_ISREG(mode):
            content = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append((path.relative_to(inputs).as_posix(), mode, content))
    return hashlib.sha256(json.dumps([PLATFORM, entries]).encode()).hexdigest()


def matching_runtime(image, key):
    tag = f"{image}:runtime"
    result = subprocess.run(["docker", "buildx", "imagetools", "inspect", "--raw", tag], capture_output=True)
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        if (error.endswith(f"{tag}: not found")
                or re.search(r"\b(manifest[ _]unknown|name[ _]unknown|404 not found)\b", error, re.I)):
            return None
        raise RuntimeError(error)
    if json.loads(result.stdout).get("annotations", {}).get(RUNTIME_KEY) == key:
        # The tag can move while two commits build. Pin the manifest we checked.
        return "sha256:" + hashlib.sha256(result.stdout).hexdigest()
    return None


def publish(image, metadata):
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        inputs = work / "inputs"
        subprocess.run(["docker", "buildx", "build", "--platform", PLATFORM, "--target", "runtime-inputs",
                        "--output", f"type=local,dest={inputs}", "."], check=True)
        key = input_key(inputs)
        digest = matching_runtime(image, key)
        if digest is None:
            print(f"Building native runtime for {key}", flush=True)
            runtime_metadata = work / "runtime.json"
            subprocess.run(["docker", "buildx", "build", "--platform", PLATFORM, "--target", "cloudrun-runtime",
                            "--build-arg", "BUILD_JOBS=8", "--annotation", f"manifest:{RUNTIME_KEY}={key}",
                            "--provenance=false", "--sbom=false", "--metadata-file", str(runtime_metadata),
                            "--output", f"type=image,name={image}:runtime,push=true,oci-mediatypes=true", "."], check=True)
            digest = json.loads(runtime_metadata.read_text())["containerimage.digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("Invalid native runtime manifest digest")
        runtime = f"{image}@{digest}"
        print(f"Building Demo from {runtime}", flush=True)
        subprocess.run(["docker", "buildx", "bake", "-f", "deploy/cloudrun/docker-bake.hcl", "--push",
                        "--provenance=false", "--sbom=false", "--metadata-file", str(metadata), "demo"],
                       env={**os.environ, "HBOT_RUNTIME": runtime}, check=True)


if __name__ == "__main__":
    publish(os.environ["HBOT_IMAGE"], Path("demo-build.json"))
