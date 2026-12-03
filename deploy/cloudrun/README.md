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

Once these files are on `dev`, switch the existing trigger to the versioned
configuration from the repository root. This also limits builds to files used by
the image or pipeline. Reapply the path filters when the image's inputs change.

```sh
gcloud builds triggers update github cd9ba3f5-9d29-4418-be82-b7df0861f7ed \
  --project=lifeai-438107 --region=global \
  --build-config=deploy/cloudrun/cloudbuild.yaml \
  --included-files="$(paste -sd, deploy/cloudrun/trigger-includes.txt)" \
  --ignored-files="$(sed -n 's|^/scripts/|scripts/|p' .dockerignore | paste -sd, -)"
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
