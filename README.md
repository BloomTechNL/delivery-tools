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
        uses: BloomTechNL/delivery-tools/notify-failure@<commit sha>
        with:
          slack-webhook-url: ${{ secrets.SLACK_WEBHOOK_URL }}
```

Problems while notifying are logged as warnings and do not fail the step.

## Development

```bash
uv run pytest
uv run mypy
uv run ruff check
uv run ruff format
```
