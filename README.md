# delivery-tools

CI/CD tooling. The logic and its tests are Python, in `src/delivery_tools` and `tests`. Where useful, a tool is exposed
through a thin layer for a specific platform, such as a GitHub action in a directory of its own.

Tools use only the standard library, so an action can run them on the runner's `python3` (3.10+) without installing anything.

## notify-pipeline

Posts a Slack message that summarises the pipeline (workflow run) it runs in: the outcome, the commit and the failed jobs, with
their failed steps and error annotations. Add it once per workflow, as a last job that needs all other jobs:

```yaml
jobs:
  # ...
  notify:
    needs: [check, deploy] # all other jobs
    if: always() # or failure(), to only hear about failures
    runs-on: ubuntu-latest
    permissions:
      actions: read # find the jobs and their failed steps
      checks: read # read the error annotations
    steps:
      - uses: BloomTechNL/delivery-tools/notify-pipeline@v2
        with:
          slack-webhook-url: ${{ secrets.SLACK_WEBHOOK_URL }}
```

A job left out of `needs` may still be running when the message is sent, so its result can be missing. A failed job counts as a
failure of the pipeline, even with `continue-on-error`.

Problems while notifying are logged as warnings and do not fail the step.

## deploy

Deploys container images to Azure App Services, using a shadow slot that is swapped into the live slot:

- `deploy-to-shadow` deploys to the shadow slots and waits until they are up.
- `deploy` swaps the shadow slots into the live slots. An app without a shadow slot, or whose live slot is down, is deployed
  straight to the live slot.
- `check` only checks that the live slots are up and run the expected version.

Apps that already run the expected version are skipped. Every app must answer 200 on `/health` and its version on `/version`.
Deploying needs a logged-in Azure CLI.

```yaml
jobs:
  deploy:
    runs-on: ubuntu-latest
    timeout-minutes: 30 # waiting for a swap has no timeout of its own
    permissions:
      contents: read
      id-token: write # log in to Azure
    steps:
      - uses: actions/checkout@v7
      - uses: azure/login@v2
        with:
          client-id: ${{ vars.AZURE_CLIENT_ID }}
          tenant-id: ${{ vars.AZURE_TENANT_ID }}
          subscription-id: ${{ vars.AZURE_SUBSCRIPTION_ID }}
      - uses: BloomTechNL/delivery-tools/deploy@v2
        with:
          command: deploy-to-shadow
          environment: test
          app-names: web api
          app-versions: 1.4.0 2.1.3
```

The optional input `config` is the path of the config file in the workspace, by default `deploy-config.json`:

```json
{
  "registry": "acme",
  "shadow_slot": "shadow",
  "environments": {
    "test": {
      "apps": {
        "web": {
          "service_name": "app-web-test",
          "resource_group": "rg-test",
          "image": "shop/web",
          "live_url": "https://web.test.example.com",
          "shadow_url": "https://web-shadow.test.example.com",
          "start_timeout_seconds": 600
        }
      }
    }
  }
}
```

`registry` is the name of the Azure container registry, without `.azurecr.io`. Leave out `shadow_url` for an app without a
shadow slot. `start_timeout_seconds` is optional and defaults to 300.

## artifact-versions

Computes a version per app: a hash of the files that end up in its image. The version only changes when the image would, so it
can be used as image tag and as the expected version for `deploy`. Run it after building the apps:

```yaml
steps:
  # ... check out and build
  - uses: BloomTechNL/delivery-tools/artifact-versions@v2
    id: artifacts
    with:
      app-names: web api # optional, by default all apps in the config file
  - run: docker build --target web --tag "shop/web:$VERSION" .
    env:
      VERSION: ${{ fromJSON(steps.artifacts.outputs.versions).web }}
```

The output `versions` is a JSON object of versions by app. For an app with a dash in its name, use
`fromJSON(...)['my-app']`.

The optional input `config` is the path of the config file in the workspace, by default `artifact-versions.json`:

```json
{
  "common_inputs": ["Dockerfile", "pnpm-lock.yaml"],
  "apps": {
    "web": ["app/web/dist", "app/web/serve-static.cjs"],
    "api": ["dist/app/api"]
  }
}
```

`apps` lists the files and directories that end up in the image of each app, and `common_inputs` those that affect all images.
Paths are relative to the workspace. A path that does not exist is an error.

## Versioning

`v2` is a moving tag that covers all tools in this repository. After a backwards-compatible change has passed CI on `main`,
move it to that commit:

```bash
git tag -f v2 && git push -f origin v2
```

A breaking change, such as a renamed input, gets a new major tag, and the old one stays where it is.

## Development

```bash
uv run pytest
uv run mypy
uv run ruff check
uv run ruff format
```
