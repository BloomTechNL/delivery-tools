# delivery-tools

CI/CD tooling. The logic and its tests are Python, in `src/delivery_tools` and `tests`. Where useful, a tool is exposed
through a thin layer for a specific platform, such as a GitHub action in a directory of its own.

Tools use only the standard library, so an action can run them on the runner's `python3` (3.10+) without installing anything.

## notify-failure

Posts a Slack message about the job it runs in: the commit, the failed steps and their error annotations.
Add it as the last step of a job:

```yaml
jobs:
  check:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      actions: read # find the failed steps
      checks: read # read the error annotations
    steps:
      # ...
      - if: failure()
        uses: BloomTechNL/delivery-tools/notify-failure@v1
        with:
          slack-webhook-url: ${{ secrets.SLACK_WEBHOOK_URL }}
```

Problems while notifying are logged as warnings and do not fail the step.

## Versioning

`v1` is a moving tag that covers all tools in this repository. After a backwards-compatible change has passed CI on `main`,
move it to that commit:

```bash
git tag -f v1 && git push -f origin v1
```

A breaking change, such as a renamed input, gets a new major tag, and the old one stays where it is.

## Development

```bash
uv run pytest
uv run mypy
uv run ruff check
uv run ruff format
```
