# Deployment

donapt is deployed on Google Cloud Run with a separate Firebase project. Visitors only need the public HTTPS URL. This guide is for setting up or updating a deployment.

## 1. Prerequisites

- Git, Python 3.12 and Docker with a Linux engine.
- Google Cloud CLI (`gcloud`) and a Google Cloud account with billing enabled.
- OpenAI and Exa API keys.

The commands use PowerShell from the repository root, with Docker and `gcloud` available in PATH. Replace the placeholders with your own values. If Docker runs only in WSL, use the corresponding Linux paths for Docker commands.

## 2. Cloud setup

### 2.1. Firebase

1. Create a separate Firebase project.
2. Create a Cloud Firestore database: Standard edition, `(default)` database, production mode and a region close to the hosting service (e.g. `europe-west1`).
3. Enable Email/Password in Firebase Authentication and create a dedicated user for the backend.
4. Insert this user's UID into [`firestore.rules`](../firestore.rules), replacing the backend UID placeholder, and publish the rules in Firestore. Do not enable public database access.
5. Register a web app in Firebase to obtain the Web API key. Keep the project ID, API key and backend user's email and password for Section 3.

No Firebase SDK is required in the frontend. The backend creates the required database records automatically.

### 2.2. Google Cloud

Create a separate Google Cloud project for hosting, link it to an active billing account and enable Cloud Run and Artifact Registry. Choose a hosting region near Firestore. The commands use `europe-west1` as an example.

```powershell
$project = "YOUR_HOSTING_PROJECT_ID"
$region = "europe-west1"
$service = "donapt"

gcloud auth login
gcloud auth list
gcloud services enable run.googleapis.com artifactregistry.googleapis.com --project=$project
gcloud iam service-accounts create donapt-runtime --project=$project
```

For an existing deployment, reuse the project, region, service and runtime account.

Use the dedicated service account as the Cloud Run runtime identity. Do not assign project roles or Secret Manager access to this account or create user-managed keys for it. The deployment identity must have permission to publish images, manage the service and use the runtime account.

## 3. Environment configuration

Copy [`.env.example`](../.env.example) to a private `.env` file and fill in the values.

```powershell
if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
}
```

| Variable | Required value |
| --- | --- |
| `DONAPT_ORIGIN` | Exact public HTTPS origin, without a trailing slash. |
| `DONAPT_COOKIE_KEY` | Random 32-byte signing key in hexadecimal format (64 characters). |
| `FIREBASE_PROJECT_ID` | Firebase project ID. |
| `FIREBASE_API_KEY` | Firebase Web API key. |
| `FIREBASE_EMAIL` | Backend user's email. |
| `FIREBASE_PASSWORD` | Backend user's password. |
| `OPENAI_API_KEY` | OpenAI API key. |
| `EXA_API_KEY` | Exa API key. |

Generate the signing key locally with `python -c "import secrets; print(secrets.token_hex(32))"`. Copy the value to the private `.env` file and keep it stable across deployments. Changing it invalidates existing visitor cookies.

The `.env` file holds private local values. The backend reads its process environment and does not load `.env` automatically. Configure the same variables directly in Cloud Run through the console or the [Cloud Run v2 API](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services), passing values in memory if using the API.

- Never commit `.env` or include it in the Docker image.
- Do not expose credentials in command arguments, logs or saved deployment manifests.
- Restrict access to the Cloud Run service and revision configuration because it contains environment values.
- Keep the runtime account without secret-reading permissions. The isolated PDF worker shares the container's service identity.

## 4. Build the production image

Use a tested Git commit. [`Dockerfile`](../Dockerfile) builds the Linux amd64 image with Python 3.12 and the pinned dependencies in [`requirements.txt`](../requirements.txt). The production lock is for Linux, not native Windows. The model and system dependencies are installed during the build.

Build from the committed files rather than the working directory. Label the image with the Git commit.

```powershell
$commit = git rev-parse --short=7 HEAD
$fullCommit = git rev-parse HEAD
$localImage = "donapt:main-$commit"

$buildDir = Join-Path $env:TEMP "donapt-build-$([guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path $buildDir | Out-Null
$archive = Join-Path $buildDir "source.zip"
$context = Join-Path $buildDir "source"

git archive --format=zip --output=$archive HEAD
if ($LASTEXITCODE -ne 0) { throw "Git archive failed" }
Expand-Archive -LiteralPath $archive -DestinationPath $context

docker buildx build --platform linux/amd64 --provenance=false --sbom=false --load `
    --label "org.opencontainers.image.revision=$fullCommit" `
    -t $localImage $context
if ($LASTEXITCODE -ne 0) { throw "Docker build failed" }

Remove-Item -LiteralPath $buildDir -Recurse -Force
```

## 5. Publish the image

Use Artifact Registry to publish the container image. The commands create a separate Docker repository for each release. Create the repository before pushing the image. If it already exists for the release, skip the creation command.

```powershell
$repository = "donapt-rel-$commit"
$registryHost = "$region-docker.pkg.dev"
$imagePath = "$registryHost/$project/$repository/donapt"
$remoteTag = "${imagePath}:main-$commit"

gcloud artifacts repositories create $repository --project=$project `
    --location=$region --repository-format=docker
if ($LASTEXITCODE -ne 0) { throw "Repository creation failed" }

gcloud auth print-access-token | docker login -u oauth2accesstoken `
    --password-stdin "https://$registryHost"
if ($LASTEXITCODE -ne 0) { throw "Registry login failed" }

docker tag $localImage $remoteTag
if ($LASTEXITCODE -ne 0) { throw "Docker tag failed" }

docker push $remoteTag
if ($LASTEXITCODE -ne 0) { throw "Docker push failed" }

docker logout "https://$registryHost"
```

Copy the manifest digest from the successful push output. Use this digest instead of the image tag or local image configuration ID.

```powershell
$digest = "sha256:YOUR_PUSHED_MANIFEST_DIGEST"
$image = "${imagePath}@$digest"
```

## 6. Deploy on Cloud Run

### 6.1. First deployment

Create a service from the published image digest in the Google Cloud console. Use the following validated configuration for the single-instance backend. CPU and memory can be adjusted after validation.

| Setting | Value |
| --- | --- |
| Service | `donapt` |
| Region | Selected hosting region (e.g. `europe-west1`) |
| Execution environment | Second generation |
| Container port | 8080 |
| CPU and memory | 2 vCPU and 2 GiB |
| Billing | Instance-based (CPU is needed between HTTP requests) |
| Automatic service scaling | Minimum 0, maximum 1 instance |
| Maximum concurrent HTTP requests per instance | 16 |
| Startup CPU boost | Disabled |
| Service account | `donapt-runtime` |
| Ingress | All; HTTPS endpoint enabled |
| Authentication | Require IAM authentication initially |
| Volume | In-memory, 128 MiB, mounted at `/pdf-tmp` |
| Environment variables | Section 3 |

Keep the Docker entrypoint (`python -m backend.entrypoint`) and default container command and arguments. It must start as root on Linux to prepare the empty PDF volume before dropping privileges.

If the final public URL is not known before creating the service, use a temporary valid HTTPS origin while the service is private. Then set `DONAPT_ORIGIN` to the final URL and deploy the corrected revision. Keep the image in Artifact Registry until this is complete.

Check that the revision is ready and accessible to an authorized Google identity. Then make the service public by granting the Invoker role to all users on this service only:

```powershell
gcloud run services add-iam-policy-binding $service --project=$project `
    --region=$region --member=allUsers --role=roles/run.invoker --condition=None
```

Keep the IAM invoker check enabled. Public access is provided by the `allUsers` binding.

### 6.2. Update an existing service

Set the project, region and service variables from Section 2.2, then build and publish the new release using Sections 4 and 5. Avoid updates during active assessments, as temporary assessment state is not transferred between revisions.

Deploy without sending traffic to the new revision. Keep the current environment variables, runtime identity and resource settings. Use a unique revision suffix if deploying the same commit again.

```powershell
$suffix = $commit
gcloud run deploy $service --project=$project --region=$region `
    --image=$image --revision-suffix=$suffix --no-traffic
if ($LASTEXITCODE -ne 0) { throw "Deployment failed" }
```

In the revision history, check that the new revision is ready and that the configuration is correct. Then move all public traffic to it.

```powershell
$revision = "$service-$suffix"
gcloud run services update-traffic $service --project=$project --region=$region `
    --to-revisions="$revision=100"
if ($LASTEXITCODE -ne 0) { throw "Traffic update failed" }
```

### 6.3. Verify the deployment

Confirm that the intended revision receives 100% of traffic. Open the configured HTTPS URL in a private browser window, without Google authentication. Check that Home and its assets load, and that `Start assessment` works when usage is available.

The following requests check the public service and Firebase connection without submitting an assessment.

```powershell
$origin = "https://YOUR_PUBLIC_HOST"
$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession

(Invoke-WebRequest -UseBasicParsing -Uri "$origin/" -WebSession $session).StatusCode
(Invoke-WebRequest -UseBasicParsing -Uri "$origin/" -WebSession $session `
    -Headers @{"X-Donapt-Bootstrap"="1"}).StatusCode
(Invoke-WebRequest -UseBasicParsing -Uri "$origin/api/v1/availability" `
    -WebSession $session -Headers @{Origin=$origin}).StatusCode
```

Expected results are 200, 204 and 204 when assessments are available. An availability response of 429 indicates a usage limit; 503 indicates temporary unavailability. Check the cause before confirming the release.

### 6.4. Rollback and registry cleanup

If a new release fails, restore traffic to a previous ready revision and verify the service. If that revision cannot be reused, republish the previous image and deploy it again.

```powershell
$previousRevision = "YOUR_PREVIOUS_READY_REVISION"
gcloud run services update-traffic $service --project=$project --region=$region `
    --to-revisions="$previousRevision=100"
```

Keep the validated image locally with its commit and registry digest. Removing the dedicated release repository after deployment is optional. Cloud Run retains the imported image for the serving revision.

If you remove the repository, verify that the active revision is ready and that the repository contains no other required images. Before creating a new revision, even for an environment-only change, republish the required image if it is no longer available in Artifact Registry.

```powershell
gcloud artifacts repositories delete $repository --project=$project --location=$region
```

Run this command only if you choose to remove the release repository. Review the confirmation prompt before deletion.

## 7. Updating the configuration

| Change | Required action |
| --- | --- |
| Application code, assets, prompts, dependencies or Dockerfile | Validate, commit, build, publish and deploy a new image. |
| Origin, API credentials or signing key | Update the Cloud Run environment and deploy a new revision; republish the image first if removed from the registry. |
| Firebase backend user or rules | Update Firebase Authentication, publish the matching rules and update the environment if credentials change. |
| Cloud Run resources or scaling | Update the service settings and repeat the relevant validation. |
