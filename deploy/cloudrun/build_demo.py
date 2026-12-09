"""Build the Demo image and promote its digest in Git history order."""
import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

RUNTIME_KEY = "io.hummingbot.runtime-inputs"
PLATFORM = "linux/amd64"


def runtime_recipe(dockerfile):
    # The Dockerfile keeps all dependencies of cloudrun-runtime before that target.
    recipe = []
    in_runtime = False
    for line in dockerfile.splitlines(keepends=True):
        words = line.lower().split()
        if words[:1] == [b"from"]:
            if in_runtime:
                break
            in_runtime = words[-2:] == [b"as", b"cloudrun-runtime"]
        recipe.append(line)
    if not in_runtime:
        raise ValueError("Missing cloudrun-runtime stage in Dockerfile")
    return b"".join(recipe)


def input_key(inputs):
    # Git checkouts assign new mtimes. Paths, modes, links and contents are
    # the build inputs that must agree across disposable Cloud Build workers.
    entries = []
    for path in sorted(inputs.rglob("*")):
        relative = path.relative_to(inputs)
        mode = path.lstat().st_mode
        content = ""
        # Cython uses the location of package markers. Their Python code
        # ships in the application layer and is not compiled by build_ext.
        if stat.S_ISLNK(mode):
            content = os.readlink(path)
        elif stat.S_ISREG(mode) and not (relative.parts[0] == "hummingbot" and path.name == "__init__.py"):
            data = path.read_bytes()
            if relative == Path("Dockerfile"):
                data = runtime_recipe(data)
            content = hashlib.sha256(data).hexdigest()
        entries.append((relative.as_posix(), mode, content))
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
                            "--output", f"type=image,name={image},push-by-digest=true,name-canonical=true,push=true,oci-mediatypes=true",
                            "."], check=True)
            digest = json.loads(runtime_metadata.read_text())["containerimage.digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("Invalid native runtime manifest digest")
        runtime = f"{image}@{digest}"
        print(f"Building Demo from {runtime}", flush=True)
        subprocess.run(["docker", "buildx", "bake", "-f", "deploy/cloudrun/docker-bake.hcl", "--push",
                        "--provenance=false", "--sbom=false", "--metadata-file", str(metadata), "demo"],
                       env={**os.environ, "HBOT_RUNTIME": runtime}, check=True)
        return digest


class PromotionState:
    """One generation-checked object in the existing Cloud Build staging bucket."""

    def __init__(self, project, region):
        bucket = f"{project}_cloudbuild"
        name = f"hummingbot-demo/{region}/promotion.json"
        self.read_url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name, safe='')}?alt=media"
        self.write_url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?" + urlencode(
            {"uploadType": "media", "name": name})
        token = subprocess.check_output(["gcloud", "auth", "print-access-token", "--quiet"], text=True).strip()
        self.headers = {"Authorization": f"Bearer {token}"}

    def read(self):
        try:
            with urlopen(Request(self.read_url, headers=self.headers), timeout=30) as response:
                return response.headers["x-goog-generation"], json.load(response)
        except HTTPError as error:
            if error.code != 404:
                raise
            return "0", {}

    def replace(self, generation, commit, owner):
        data = json.dumps({"commit": commit, "owner": owner}).encode()
        request = Request(f"{self.write_url}&ifGenerationMatch={int(generation)}", data=data,
                          headers={**self.headers, "Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)["generation"]
        except HTTPError as error:
            if error.code != 412:
                raise
            return None


def follows(previous, commit):
    if previous == commit:
        return True
    if not re.fullmatch(r"[0-9a-f]{40}", previous):
        raise ValueError("Invalid commit in the Demo promotion state")
    git = ["git", "-c", f"safe.directory={Path.cwd()}"]
    # A shallow triggering checkout still has the parent headers of its tip.
    headers = subprocess.check_output([*git, "cat-file", "-p", commit]).partition(b"\n\n")[0]
    if f"parent {previous}".encode() in headers.splitlines():
        return True
    shallow = subprocess.check_output([*git, "rev-parse", "--is-shallow-repository"], text=True).strip() == "true"
    if shallow or subprocess.run([*git, "cat-file", "-e", previous], stderr=subprocess.DEVNULL).returncode:
        fetch = [*git, "fetch", "--quiet", "--no-tags", "--filter=tree:0"]
        if shallow:
            fetch.append("--unshallow")
        subprocess.run([*fetch, "origin", previous, commit], check=True)
    for ancestor, descendant in ((previous, commit), (commit, previous)):
        result = subprocess.run([*git, "merge-base", "--is-ancestor", ancestor, descendant])
        if result.returncode == 0:
            return ancestor == previous
        if result.returncode != 1:
            result.check_returncode()
    raise ValueError("Automatic promotion requires a descendant of the selected Demo commit")


def build_finished(project, location, build):
    status = subprocess.check_output(["gcloud", "builds", "describe", build, f"--project={project}",
                                      f"--region={location}", "--format=value(status)"], text=True).strip()
    return status in {"SUCCESS", "FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED"}


def deploy_and_tag(project, region, image, digest, runtime_digest):
    reference = f"{image}@{digest}"
    flags = [f"--region={region}", f"--project={project}"]
    service = ["gcloud", "run", "services"]
    result = subprocess.run([*service, "update", "hummingbot-demo", f"--image={reference}", "--no-traffic",
                             *flags, "--quiet", "--format=value(status.latestCreatedRevisionName)"],
                            stdout=subprocess.PIPE, text=True)
    if result.returncode:
        subprocess.run(["gcloud", "run", "revisions", "list", "--service=hummingbot-demo", *flags,
                        f"--filter=spec.containers.image={reference}", "--limit=1", "--sort-by=~metadata.creationTimestamp",
                        "--format=yaml(metadata.name,status.conditions)"])
        result.check_returncode()
    revision = result.stdout.strip()
    if not re.fullmatch(r"hummingbot-demo-[a-z0-9-]+", revision):
        raise RuntimeError("Cloud Run did not identify the updated Demo revision")
    deployed_image = subprocess.check_output(
        ["gcloud", "run", "revisions", "describe", revision, *flags,
         "--format=value(spec.containers[0].image)"], text=True).strip()
    if deployed_image != reference:
        raise RuntimeError(f"Cloud Run revision {revision} did not use the selected Demo image")
    subprocess.run([*service, "update-traffic", "hummingbot-demo", f"--to-revisions={revision}=100",
                    *flags, "--quiet"], check=True)
    serving = json.loads(subprocess.check_output([*service, "describe", "hummingbot-demo", *flags,
                                                  "--format=json(status.traffic)"], text=True))
    traffic = serving["status"].get("traffic", [])
    active = {(target.get("revisionName"), target["percent"]) for target in traffic if target.get("percent", 0) > 0}
    if active != {(revision, 100)}:
        raise RuntimeError(f"Cloud Run did not route all Demo traffic to {revision}")
    for tag, manifest in (("runtime", runtime_digest), ("latest", digest)):
        subprocess.run(["gcloud", "artifacts", "docker", "tags", "add", f"{image}@{manifest}", f"{image}:{tag}",
                        f"--project={project}", "--quiet"], check=True)


def promote(state, *, project, region, build_location, build_id, commit, image, digest, runtime_digest):
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or not all(
            re.fullmatch(r"sha256:[0-9a-f]{64}", value) for value in (digest, runtime_digest)):
        raise ValueError("Invalid Demo commit or image digest")
    owner = f"{build_location}/{build_id}"
    while True:
        generation, current = state.read()
        if generation != "0" and not follows(current["commit"], commit):
            print(f"Skipping {commit} because Demo already selected its descendant {current['commit']}", flush=True)
            return
        holder = current.get("owner")
        if holder and holder != owner and not build_finished(project, *holder.split("/", 1)):
            time.sleep(2)
            continue
        claimed = state.replace(generation, commit, owner)
        if claimed is not None:
            break
    try:
        print(f"Deploying {image}@{digest} from {commit}", flush=True)
        deploy_and_tag(project, region, image, digest, runtime_digest)
    finally:
        # Keep the selected commit even on failure. A retry or descendant may
        # finish promotion, but an older job cannot roll the service back.
        if state.replace(claimed, commit, None) is None:
            raise RuntimeError("Demo promotion ownership changed unexpectedly")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "promote"), default="build", nargs="?")
    metadata = Path("demo-build.json")
    runtime_file = Path("demo-runtime.digest")
    if parser.parse_args().action == "build":
        runtime_digest = publish(os.environ["HBOT_IMAGE"], metadata)
        runtime_file.write_text(runtime_digest)
    else:
        project, region = os.environ["HBOT_PROJECT"], os.environ["HBOT_REGION"]
        promote(PromotionState(project, region), project=project, region=region,
                build_location=os.environ["HBOT_BUILD_LOCATION"], build_id=os.environ["HBOT_BUILD_ID"],
                commit=os.environ["HBOT_COMMIT"], image=os.environ["HBOT_IMAGE"],
                digest=json.loads(metadata.read_text())["demo"]["containerimage.digest"],
                runtime_digest=runtime_file.read_text().strip())


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from error
