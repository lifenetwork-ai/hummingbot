"""List old Hummingbot manifests for DevOps review using read-only GCP calls."""
import argparse
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone


def candidates(images, package, revision_images, cutoff):
    def uploaded(row):
        return datetime.fromisoformat(row["createTime"].replace("Z", "+00:00"))

    versions = sorted((row for row in images if row["package"] == package), key=uploaded, reverse=True)
    result = []
    for row in versions[20:]:
        tags = row["tags"]
        # gcloud returns at most 100 tags. An incomplete list can hide a manual pin.
        if len(tags) >= 100 or any(not re.fullmatch(r"[0-9a-f]{40}", tag) for tag in tags):
            continue
        image = f'{package}@{row["version"]}'
        if uploaded(row) < cutoff and image not in revision_images:
            result.append({"image": image, "tags": tags, "created": row["createTime"],
                           "manifest_bytes": int(row["metadata"]["imageSizeBytes"])})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--region", default="asia-southeast1")
    args = parser.parse_args()
    repository = f"{args.region}-docker.pkg.dev/{args.project}/cloud-run-source-deploy"
    packages = [f"{repository}/hummingbot/{name}" for name in ("hummingbot-demo-base", "hummingbot-demo")]

    def read(*command, fields):
        output = subprocess.check_output(["gcloud", *command, f"--project={args.project}", f"--format=json({fields})"])
        return json.loads(output)

    service = read("run", "services", "describe", "hummingbot-demo", f"--region={args.region}",
                   fields="status.traffic,status.latestReadyRevisionName")["status"]
    revisions = read("run", "revisions", "list", "--service=hummingbot-demo", f"--region={args.region}",
                     fields="metadata.name,status.imageDigest")
    # Fail closed if a revision does not expose its resolved digest.
    by_revision = {r["metadata"]["name"]: r["status"]["imageDigest"] for r in revisions}
    protected = set(by_revision.values())
    if not protected or any("@sha256:" not in image for image in protected):
        raise ValueError("Cannot resolve Demo revision image digests")
    serving = {by_revision[t.get("revisionName") or service["latestReadyRevisionName"]]
               for t in service["traffic"] if t.get("percent", 0) > 0 or t.get("tag")}
    cutoff = datetime.now(timezone.utc) - timedelta(days=14)
    match = " OR ".join(f'package="{package}"' for package in packages)
    images = read("artifacts", "docker", "images", "list", repository, "--include-tags", "--page-size=1000", f"--filter={match}",
                  fields="package,version,createTime,tags,metadata.imageSizeBytes")
    for package in packages:
        old = candidates(images, package, protected, cutoff)
        stored = {f'{package}@{row["version"]}' for row in images if row["package"] == package}
        missing = sorted(image for image in serving - stored if image.startswith(f"{package}@"))
        print(json.dumps({"package": package, "versions": len(stored), "missing_serving_images": missing,
                          "count": len(old), "manifest_bytes": sum(r["manifest_bytes"] for r in old),
                          "candidates": old}))


if __name__ == "__main__":
    main()
