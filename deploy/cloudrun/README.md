# Cloud Run deployment assets

The canonical [Cloud Run operations guide](../../docs/cloudrun.md) covers build,
configuration, logging, verification and deployment.

- [Service template](service.example.yaml): fill/review before deployment.
- [First deployment checklist](../../docs/cloudrun.md#first-deployment-checklist):
  project/DB/secrets worksheet, stopped startup and FE access verification.
- [Demo preset](demo/): see [OKX operations](../../docs/okx-operations.md#demo-preset).
- [Runtime packager](package_runtime.py): used by the Cloud Run Docker target.

## Demo Cloud Build

After the trigger switch below, each Demo build publishes `hummingbot-demo:latest`
and deploys its manifest digest. The build log and image metadata record the
commit SHA. For a long-lived rollback, retain a tag on the image digest of the
revision actually serving traffic. [Cloud Build configuration](cloudbuild.yaml)

The first build publishes a compiled Linux amd64 image as `hummingbot-demo:runtime`.
Later builds read its manifest and reuse that exact digest when the Dockerfile,
dependency files, packaging code and native sources match. A change to one of
those inputs replaces the runtime tag. Python strategy and profile edits only
publish the application image. Both moving tags leave their previous digests
eligible for the repository's existing untagged retention rules when no other tag
points to them.

Push application or image changes to `dev` to build and deploy Demo. The
`hummingbot-demo` trigger reads `deploy/cloudrun/cloudbuild.yaml` from the pushed
commit. To switch an existing inline trigger after the file reaches `dev`, or to
update its path filters when image inputs change, run this from the repository
root. The export retains the trigger ID, GitHub branch and service account.

```sh
trigger_dir=$(mktemp -d)
gcloud builds triggers describe cd9ba3f5-9d29-4418-be82-b7df0861f7ed \
  --project=lifeai-438107 --region=global --format=json > "$trigger_dir/before.json" &&
jq -e --rawfile includes deploy/cloudrun/trigger-includes.txt --rawfile ignores .dockerignore '
  del(.build)
  | .filename = "deploy/cloudrun/cloudbuild.yaml"
  | .includedFiles = ($includes | split("\n") | map(select(length > 0)))
  | .ignoredFiles = ($ignores | split("\n") | map(select(startswith("/scripts/")) | ltrimstr("/")))
' "$trigger_dir/before.json" > "$trigger_dir/trigger.json" &&
gcloud builds triggers import --project=lifeai-438107 --region=global \
  --source="$trigger_dir/trigger.json"
```

Verify the first build records the native runtime digest, the Demo digest and
the revision's startup outcome. On the next application-only build, the log
should contain `Building Demo from` with the same runtime digest.

### Existing registry history

Generate a read-only inventory for the two exact historical packages.

```sh
python3 deploy/cloudrun/preview_legacy_images.py --project=lifeai-438107 > /tmp/hummingbot-registry-preview.jsonl
```

The preview keeps the 20 newest versions per package, everything uploaded in
the last 14 days, images referenced by any Demo revision, and tags other than
full Git SHAs. `missing_serving_images` lists routed or traffic-tagged revision
images that can no longer be pulled from the package. Before approving deletion,
check the candidate digests against other consumers and externally retained
rollback references. Layer sharing means the sum of manifest sizes can exceed
the physical bytes released.
