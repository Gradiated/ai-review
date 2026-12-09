# Gradiated AI Review

Central reusable GitHub Actions workflow and runner for parallel **Claude Code** (`/code-review`) and **Codex CLI** (`codex exec review`) pull request reviews routed through the Gradiated tailnet Internal AI Gateway (`tag:ai-review` → `tag:internal-ai-gateway:8317`), approving via the `gradiated-review` GitHub App.

## Usage in any repository

Add `.github/workflows/ai-review-gate.yml` pinned to a full commit SHA of `Gradiated/ai-review`:

```yaml
name: AI review gate

on:
  pull_request_target:
    types: [opened, synchronize, reopened, ready_for_review]
  issue_comment:
    types: [created]
  schedule:
    - cron: "*/15 * * * *"
  workflow_dispatch:
    inputs:
      pr:
        description: Pull request number
        required: true
      mode:
        description: Execution mode
        type: choice
        default: review
        options:
          - review
          - gate-only
      force:
        description: Force re-running Claude and Codex even if already reviewed on head
        type: boolean
        default: false

permissions: {}

concurrency:
  group: >-
    ${{
      github.event_name == 'schedule' && 'ai-review-sweep' ||
      (github.event_name == 'issue_comment' && format('ai-review-comment-{0}', github.event.comment.id) ||
        format('ai-review-gate-{0}', github.event.pull_request.number || inputs.pr))
    }}
  cancel-in-progress: ${{ github.event_name == 'pull_request_target' && !github.event.pull_request.head.repo.fork && github.actor != 'dependabot[bot]' }}

jobs:
  ai-review:
    uses: Gradiated/ai-review/.github/workflows/review.yml@<40-char-sha> # v1.0.0
    permissions:
      actions: write
      contents: read
      id-token: write
      pull-requests: read
      statuses: write
    with:
      pr: ${{ inputs.pr || '' }}
      mode: ${{ inputs.mode || 'review' }}
      force: ${{ inputs.force || false }}
    secrets: inherit
```

## Repository prerequisites

1. Add the repository's `environment:ai-review-gate` OIDC subject to `ai_review_github_oidc_subjects` in `Gradiated/infrastructure` (`environments/prod/us-east-1/terraform/tailscale/terragrunt.hcl`).
2. Install the `gradiated-review` GitHub App on the repository.
3. Create the `ai-review-gate` environment with deployment branch policy restricted to `main`, containing secrets:
   - `AI_REVIEW_APP_PRIVATE_KEY`
   - `INTERNAL_AI_GATEWAY_API_KEY`
4. Set repository variables:
   - `AI_REVIEW_APP_CLIENT_ID` (`Iv23liZnJ2WN5z1BGUIb`)
   - `TAILSCALE_AI_REVIEW_CLIENT_ID`
   - `TAILSCALE_AI_REVIEW_AUDIENCE`
   - Optional overrides: `AI_REVIEW_CLAUDE_MODEL` (default `claude-opus-5-5`), `AI_REVIEW_CODEX_MODEL` (default `gpt-6.2-sol`), `AI_REVIEW_CLAUDE_EFFORT` (`high`), `AI_REVIEW_CODEX_EFFORT` (`high`), `INTERNAL_AI_GATEWAY_BASE_URL`, `AI_REVIEW_STATUS_AS_APP`.

## Behavior

- **Immediate parallel feedback:** `claude-review` and `codex-review` run concurrently; whichever finishes first posts its review summary and inline diff comments immediately without waiting for the other.
- **Smart incremental reviews on follow-up commits:** On each new push (`synchronize`), any reviewer that already passed an earlier ancestor commit with no unaddressed blocking (P0/P1) findings reviews **only the incremental diff since its last passing commit** (`last_pass..head`) while keeping full repo context. Reviewers with an open blocking finding, force-pushed/rebased branches, or `/review --force` runs automatically fall back to the full PR diff (`base...head`) so a P0/P1 blocker can never be bypassed by an unrelated commit.
- **Dual-reviewer approval gate:** `gate` waits for both reviewers and posts `APPROVE` only when both pass with zero blocking (`P0`/`P1`) findings, every earlier blocking finding is followed by a clean review of a newer commit from that reviewer, neither reviewer failed on `head`, and all review threads are resolved (`<= 100`).
- **Commands:** Comment `@gradiated-review` or `/review` (with write access) to re-check or retry a missing/failed/fork PR review; comment `/review --force` to force both reviewers to re-run on the current commit.
