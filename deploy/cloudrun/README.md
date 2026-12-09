# Cloud Run deployment assets

The canonical [Cloud Run operations guide](../../docs/cloudrun.md) covers build,
configuration, logging, verification and deployment.

- [Service template](service.example.yaml): fill/review before deployment.
- [First deployment checklist](../../docs/cloudrun.md#first-deployment-checklist):
  project/DB/secrets worksheet, stopped startup and FE access verification.
- [Demo preset](demo/): see [OKX operations](../../docs/okx-operations.md#demo-preset).
- [Runtime packager](package_runtime.py): used by the Cloud Run Docker target.

## Demo Cloud Build

Each build uploads its candidate images by digest. The deploy step selects a
commit in Git history order and creates a revision with the selected digest.
It routes 100% of Demo traffic to that revision and verifies the routing before
tagging its native base as `hummingbot-demo:runtime` and the serving image as
`hummingbot-demo:latest` under the same promotion lock. The
build log and image metadata record the commit SHA. For a long-lived rollback,
retain a tag on the digest of the revision serving traffic. [Cloud Build configuration](cloudbuild.yaml)

Concurrent builds coordinate through one object at
`gs://${PROJECT_ID}_cloudbuild/hummingbot-demo/${_REGION}/promotion.json`.
For the first rollout, let any builds using the previous deploy step finish
so all subsequent deploys coordinate through this object. Its generation
protects each update. A build skips deployment if a descendant
has already claimed that slot. It waits for an active holder and can take over
after Cloud Build reports the holder has finished. A failed deployment can be
retried at the same commit or a descendant. To roll back through this trigger,
push a revert commit to `dev`. Keep this object when cleaning the
staging bucket. The build service account needs to read and replace the object
and read build status. [Cloud Storage request preconditions](https://docs.cloud.google.com/storage/docs/request-preconditions)

Builds read the selected Linux amd64 runtime manifest and reuse its digest when
the native Dockerfile stages, dependency files, packaging code, native sources
and package marker paths match. Application labels, strategies, profiles and the
Python contents of package markers can change independently. Both moving tags
leave their previous digests eligible for the repository's existing untagged
retention rules when no other tag points to them.

Push application or image changes to `dev` to build and deploy Demo. Edits
confined to `test/e2e/offline/scenarios/`, `scripts/test_*.py` or the host load-test
helpers run in CI and skip the Demo build. The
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
