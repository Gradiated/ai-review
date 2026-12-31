# Gradiated AI Review

Central reusable GitHub Actions workflow and runner for parallel **Claude Code** (`/code-review`) and **Codex CLI** (`codex exec review`) pull request reviews routed through the Gradiated tailnet Internal AI Gateway (`tag:ai-review` → `tag:internal-ai-gateway:8317`), approving via the `gradiated-review` GitHub App.

## Usage in any repository

### Private repositories (`pull_request_target`)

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
  # Isolate issue_comment events so unauthorized or skipped runs never collide
  # with or cancel an in-flight PR review. Trust can't be checked in a concurrency
  # key, so this is deliberate even though it allows rare overlaps:
  # - An `@gradiated-review` run can run alongside another run for the same PR
  #   and review a head a second time. It skips replies the other run already
  #   answered on that commit, though two finishing together can both answer.
  # - In the per-PR group, a newer dispatch (a push, a reply) replaces a queued
  #   one, even a manual `force` dispatch. Every run re-checks open replies, and
  #   a `/review --force` comment runs in its own group, so it can't be replaced.
  group: >-
    ${{
      github.event_name == 'schedule' && 'ai-review-sweep' ||
      (github.event_name == 'issue_comment' && format('ai-review-comment-{0}', github.event.comment.id) ||
        format('ai-review-gate-{0}', github.event.pull_request.number || inputs.pr))
    }}
  cancel-in-progress: ${{ github.event_name == 'pull_request_target' && !github.event.pull_request.head.repo.fork && github.actor != 'dependabot[bot]' }}

jobs:
  ai-review:
    uses: Gradiated/ai-review/.github/workflows/review.yml@<40-char-sha> # v1.5.0
    # Exactly the permissions review.yml's jobs request. ai-review's CI calls
    # review.yml with this same grant, so a release that needed more would fail
    # there before any caller pins it. Reviews, approvals and replies are posted
    # with the GitHub App token review.yml mints from the AI_REVIEW_APP_*
    # settings, not with GITHUB_TOKEN, so `pull-requests: read` is enough here.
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

### Replies on findings (all repositories)

Add `.github/workflows/ai-review-reply.yml`, pinned to the same SHA, so a reply on a finding gets it re-checked:

```yaml
# Replies on AI review findings. This event runs from the PR's merge ref, so a PR
# can edit this file. It therefore passes no secrets and grants only the two
# permissions below, and reply.yml only dispatches ai-review-gate.yml on main.
#
# reply.yml's one job requests exactly those permissions. It skips replies that
# aren't on a Claude or Codex finding or that come from someone the gate wouldn't
# trust, then dispatches the gate with only `pr` and `mode=review`. That run
# reviews head if it hasn't been reviewed. Every gate run, gate-only ones
# included, re-checks every finding with an unanswered trusted reply, so a reply
# that one run misses is answered by the next run on that PR.
# Replies on drafts are skipped, like pushes to drafts; the review that runs when
# the PR is marked ready re-checks them. GitHub doesn't run this event while a PR
# conflicts with main; those replies are re-checked on the next push.
# See https://github.com/Gradiated/ai-review for full behavior and rules.
name: AI review reply

on:
  pull_request_review_comment:
    types: [created]

permissions: {}

jobs:
  ai-review-reply:
    # Human replies on open, non-draft, same-repo PRs into main. Fork PRs get a
    # read-only token here, so maintainers post a top-level PR comment with
    # `@gradiated-review` on those instead. Dependabot PRs are included because the
    # gate's sweep reviews them. reply.yml checks who replied: everyone counts in a
    # private repo; elsewhere owners, members, collaborators and anyone with write
    # access do, the same rule the gate uses when it reads a thread.
    if: >-
      github.event.comment.in_reply_to_id &&
      github.event.comment.user.type == 'User' &&
      github.event.pull_request.state == 'open' &&
      !github.event.pull_request.draft &&
      github.event.pull_request.base.ref == 'main' &&
      github.event.pull_request.head.repo.full_name == github.repository
    uses: Gradiated/ai-review/.github/workflows/reply.yml@<40-char-sha> # v1.5.0
    permissions:
      actions: write
      pull-requests: read
```

It is separate from `ai-review-gate.yml` so the gate, which gets the review secrets, only ever runs from main.

### Public repositories (`workflow_run` + `ai-review-trigger.yml`)

GitHub blocks `pull_request_target` on public repositories by default, so a tiny unprivileged trigger workflow runs on `pull_request` and the gate runs on its `workflow_run`. The gate checks the triggering run in both `concurrency` and `jobs.ai-review.if`. The 15-minute `sweep` also catches any same-repo PR that missed its trigger (e.g., cleared merge conflicts) as well as Dependabot PRs. Add the reply workflow above too.

`.github/workflows/ai-review-trigger.yml`:

```yaml
# Lightweight pull_request trigger for ai-review-gate.yml on public repositories
# where GitHub blocks pull_request_target by default. Only targets main because
# the reusable gate protects PRs into main; trust/origin/draft/Dependabot checks
# are enforced in ai-review-gate.yml and Gradiated/ai-review on main.
name: AI review trigger

on:
  pull_request:
    branches: [main]
    types: [opened, synchronize, reopened, ready_for_review]

permissions: {}

concurrency:
  group: ai-review-trigger-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  trigger:
    if: github.event.pull_request.head.repo.full_name == github.repository && !github.event.pull_request.draft && github.actor != 'dependabot[bot]'
    runs-on: ubuntu-latest
    timeout-minutes: 2
    steps:
      - name: Emit trigger signal
        run: echo "Triggering AI review gate for PR ${{ github.event.pull_request.number }}"
```

`.github/workflows/ai-review-gate.yml`:

```yaml
# Parallel Claude Code + Codex AI review gate via Gradiated/ai-review.
# See https://github.com/Gradiated/ai-review for full behavior and rules.
name: AI review gate

on:
  workflow_run:
    workflows: ["AI review trigger"]
    types: [completed]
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
  # Isolate issue_comment and cancelled/fork/Dependabot/non-main workflow_run
  # events so unauthorized or skipped runs never collide with or cancel an
  # in-flight PR review. Trust can't be checked in a concurrency key, so this is
  # deliberate even though it allows rare overlaps:
  # - An `@gradiated-review` run can run alongside another run for the same PR
  #   and review a head a second time. It skips replies the other run already
  #   answered on that commit, though two finishing together can both answer.
  # - In the per-PR group, a newer dispatch (a push, a reply) replaces a queued
  #   one, even a manual `force` dispatch. Every run re-checks open replies, and
  #   a `/review --force` comment runs in its own group, so it can't be replaced.
  group: >-
    ${{
      github.event_name == 'schedule' && 'ai-review-sweep' ||
      (github.event_name == 'issue_comment' && format('ai-review-comment-{0}', github.event.comment.id) ||
        (github.event_name == 'workflow_run' &&
          !(github.event.workflow_run.conclusion == 'success' &&
            github.event.workflow_run.event == 'pull_request' &&
            github.event.workflow_run.head_repository.full_name == github.repository &&
            github.event.workflow_run.actor.login != 'dependabot[bot]' &&
            github.event.workflow_run.pull_requests[0] != null &&
            github.event.workflow_run.pull_requests[0].base.ref == 'main') &&
          format('ai-review-run-{0}', github.event.workflow_run.id) ||
          format('ai-review-gate-{0}', github.event.workflow_run.pull_requests[0].number || inputs.pr)))
    }}
  cancel-in-progress: ${{ github.event_name == 'workflow_run' && github.event.workflow_run.conclusion == 'success' && github.event.workflow_run.event == 'pull_request' && github.event.workflow_run.head_repository.full_name == github.repository && github.event.workflow_run.actor.login != 'dependabot[bot]' && github.event.workflow_run.pull_requests[0] != null && github.event.workflow_run.pull_requests[0].base.ref == 'main' }}

jobs:
  ai-review:
    if: >-
      github.event_name != 'workflow_run' ||
      (github.event.workflow_run.conclusion == 'success' &&
        github.event.workflow_run.event == 'pull_request' &&
        github.event.workflow_run.head_repository.full_name == github.repository &&
        github.event.workflow_run.actor.login != 'dependabot[bot]' &&
        github.event.workflow_run.pull_requests[0] != null &&
        github.event.workflow_run.pull_requests[0].base.ref == 'main')
    uses: Gradiated/ai-review/.github/workflows/review.yml@<40-char-sha> # v1.5.0
    # Exactly the permissions review.yml's jobs request. ai-review's CI calls
    # review.yml with this same grant, so a release that needed more would fail
    # there before any caller pins it. Reviews, approvals and replies are posted
    # with the GitHub App token review.yml mints from the AI_REVIEW_APP_*
    # settings, not with GITHUB_TOKEN, so `pull-requests: read` is enough here.
    permissions:
      actions: write
      contents: read
      id-token: write
      pull-requests: read
      statuses: write
    with:
      pr: ${{ inputs.pr || github.event.workflow_run.pull_requests[0].number || '' }}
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

### Claude review output

The runner accepts a JSON findings array or an explicit standalone clean verdict. Text before findings in a code block is fine. Text after them, or with an empty array, could name a problem that the array leaves out, or files that weren't reviewed.

If the first attempt gives any other reply, a second Claude call reads it and submits its verdict as structured output (`--json-schema`). That call has no code tools and doesn't review anything itself, because a quick second review could miss what `/code-review` found. It submits every problem the reply reports, and whether the reply is the whole verdict of a finished review. The review fails if it isn't, or if the call fails or submits no verdict. A reply that says the review couldn't run fails without that call. Format errors report the shape and character count without quoting the reply.

If Claude's API call fails on the first attempt, the runner runs the same review once more. If that fails too, the error names only the HTTP status or connection error, because the rest of the message can hold internal addresses. `503 auth_unavailable` means the gateway has no usable Claude account, so that review fails without a second attempt. If it continues, someone has to sign in to the gateway again.

Any other failure of a Claude or Codex review keeps its own text, with IP addresses and the gateway's host replaced by `<address>`. If the call that reads a reply fails, the error quotes nothing.

### Claude severity guide

Claude follows this guide when it re-checks a finding someone replied to. It defaults to approval. For a blocker, it identifies the changed code, the supported input or configuration that reaches it and the serious consequence of shipping. A direct code trace is enough.

Claude's reviews don't get this guide. `/code-review` uses its own labels: `important` (a bug the change adds or makes worse) is posted as P1, `pre_existing` as P2 and `nit` as P3.

| Severity | Merge | Impact |
| --- | --- | --- |
| P0 | Block | Emergency such as a broad outage, catastrophic data loss or critical compromise. |
| P1 | Block | Demonstrable regression in an essential production flow, serious access-control or data integrity failure, or a required build or production deployment that cannot complete. |
| P2 | Advise | Bounded bug, meaningful coverage gap, incomplete operational guidance or risk requiring a future configuration change. |
| P3 | Advise | Minor usability, maintainability or diagnostic issue. |
| P4 | Advise | Optional polish. Skip low-value nits. |

For example, losing essential alerts because the only deployed scraper is blocked can be P1. A check that would miss a hypothetical second scraper is at most P2. Codex keeps its own severity scale.

### Review behavior

- **Fork PRs:** A maintainer with write access can comment `@gradiated-review` to request review or `/rereview` to rerun both reviewers. The app posts findings and the commit status as usual. A passing review posts a `COMMENT` and leaves approval to a maintainer. Fork pushes and the scheduled approval sweep do not trigger reviews.

- Claude and Codex post independently. P0/P1 findings get a thread on the changed line or file when possible. Claude lists P2 through P4 in the review summary with locations, even on the first review. This keeps optional advice from holding up merges in repositories that require resolved conversations. Codex can open inline P2/P3 threads on its first review and uses the summary for later advice.
- **Smart incremental reviews on follow-up commits:** On each new push (`synchronize`), any reviewer that already passed an earlier ancestor commit with no unaddressed blocking (P0/P1) findings reviews **only the incremental diff since its last passing commit** (`last_pass..head`) while keeping full repo context. Reviewers with an open blocking finding, force-pushed/rebased branches, branches that merged in `main` since the last pass, or `/review --force` runs automatically fall back to the full PR diff (`base...head`) so a P0/P1 blocker can never be bypassed by an unrelated commit.
- **What the reviewers read of the PR discussion:** Codex's review gets the PR description, review threads people started, PR comments and review summaries, and, once there are any, every earlier Claude and Codex finding with its thread state (open/resolved/outdated) and replies. A re-check gets the finding and its thread (see "Replies on a finding" below). Claude's review gets the commit range but none of the discussion, so its findings are checked against the discussion afterwards (see "Settled findings" below). Human posts count only from the PR author and repository owners/members/collaborators. In a private repository that is everyone who can comment. In a public or internal one it goes by GitHub's author association plus write access to the repository, since GitHub reports org members whose membership is private as outside contributors there. Other commenters and all bots are ignored.
  - **Explanations** (the input can't occur, it's handled elsewhere, it's intended) are checked against the code. A finding is dropped if the explanation holds up and re-raised, naming whose reply it disputes, if not. A re-check doesn't drop a P0/P1 on an outside contributor's explanation alone (see "Replies on a finding").
  - **Decisions** (risk accepted, won't fix, deferred to a follow-up, out of scope, deliberate trade-off) are respected even though the issue is still in the code. That holds whether the decision is in a reply, a comment, a review thread or the PR description, and it covers issues never raised as findings. A decision is final at every severity, even if the reviewer disagrees. Only owners, members and collaborators can make decisions; an outside contributor's or a bot's PR description can't accept a risk for the project.
  - **Settled findings:** a second Claude call matches each finding from Claude's review to the PR's discussion, even if the finding is reworded or on another line, and copies the words that accept it. The runner counts the finding as settled only if those words are in the reply, comment or description the call names, and the person it names wrote them and is an owner, member or collaborator. The sentence must use words that say so: "accepting this risk", "won't fix", "leaving as is", "ignore this", "out of scope", "by design", "known limitation" or "deferred to a follow-up". One that only says what the change does, or turns such words down ("can't leave this as is"), doesn't count. In a list, each item needs the words itself: a heading such as "Accepted:" above it may not be enough. If a re-check already recorded the acceptance in that thread, it stands whatever its words. That's final at every severity, even if the reviewer disagrees. A settled finding opens no thread and doesn't block: Claude's review summary lists it in full under "Already settled", with a link to the acceptance. Every other finding posts as usual, and so do all of them if the call fails, which the summary says. That includes a finding someone explained away or said they fixed, whatever a re-check made of it, and one that objects to a change an earlier finding asked for. The call never changes a severity. A PR comment doesn't start a run, so an acceptance there applies from the next review. The check sees the last 10 posts of a thread, the first 2,000 characters of a reply or comment and the first 4,000 of the PR description. Only a post that fits those limits in full can settle a finding, so keep an acceptance short: in a longer one, the part that isn't seen could hold it back. The same goes for a PR description with a hidden comment (`<!-- … -->`), and for a comment with a review command that loses the word "force" or "rereview" from inside or at the end of its text, since those aren't shown to the reviewers. So to accept a finding and ask for a new review in one comment, start with the command: "Accepting this risk. @gradiated-review rereview" doesn't count, but `@gradiated-review rereview` with "Accepting this risk." in a new paragraph below it does. Unless a re-check recorded the acceptance, a thread settles nothing if a person's reply is cut or any post is missing, such as one by another bot or by an outside contributor other than the PR author. The finding then posts and blocks. To hold a PR after accepting a finding, request changes, as a later reply that takes it back may not be seen.
  - **Findings raised again before anyone answers:** the same call says whether a P0/P1 finding from Claude's review repeats an earlier Claude or Codex P0/P1 whose thread is open and hasn't been accepted, withdrawn or lowered below P1, with no reply waiting for a re-check. Claude reuses a thread only when the PR's author is an owner, member or collaborator. Such a finding opens no second thread. Claude's review summary lists it in full under "Already in an open thread", with a link, and it still blocks merging. If a clean review had cleared the earlier finding, its thread blocks again. The open thread then counts for both reviews: accepting the finding there, resolving the thread or a re-check that withdraws the finding clears both. So a reply sent while the review ran counts for the repeat too, once its re-check has answered it. A re-check of an older commit than the one just reviewed doesn't clear the repeat, unless it recorded an acceptance. A finding posts as usual if the call isn't sure or doesn't give each finding one clear answer, if it's on another file than the thread, if another finding in the same review matches that thread too, or if the thread was resolved or cleared while the review ran. Codex's repeats still open a second thread.
  - **Re-reviews:** Codex drops fixed findings, reassesses unanswered blockers and skips earlier advisory findings. New advisory findings go in the review summary, not threads.
  - **Dismissing a finding:** every finding thread ends with `_Dismiss this if you don't think it's worth fixing: resolve the thread._` Resolving a P0/P1 finding thread (by a collaborator/maintainer with write access, or anyone in a private repo) clears that blocker from the merge gate without requiring a code change. Only a person resolving it counts. Once all P0/P1 findings are addressed or resolved, comment `@gradiated-review` to approve immediately (or wait for the 15-minute sweep). To request a fresh re-review even after threads are resolved, comment `/rereview` (or `@gradiated-review rereview` / `/review --force`).
  - **Replies on a finding:** to dispute a finding or accept its risk, reply on it (or resolve the thread directly if you disagree). A reply on a Claude or Codex finding thread has the reviewer that raised it re-check just that finding against the current code and the thread, without a push and without a full review. It answers in the thread: accepted, withdrawn, or still stands at the same or a lower severity (never higher). While only an outside contributor has replied since the last re-check, a finding that blocks merging stays where it stands. The answer gives the reviewer's reasons (or why an acceptance doesn't count) and says a maintainer can comment `@gradiated-review` on the PR for a new review, or accept the finding and then comment that. A clean new review clears it. If someone with write access (anyone, in a private repo) already resolved the thread and the re-check withdraws the finding, it doesn't reply: it records the result on the finding comment, an edit that sends no notification. A withdrawn or lowered P0/P1 stops blocking the gate, but its thread stays open until a person resolves it, which repos that require resolved threads need before merging. A newer reply gets another re-check, and the latest one counts. To dispute a withdrawal, reply in the thread. An overlapping run skips replies already answered on the same commit, and on a same-repo, non-draft PR a run overtaken by a push leaves its answers to the run for the new commit. Up to 4 threads per reviewer per run, P0/P1 findings first, then unresolved threads, then newest replies; the run queues another for the rest. Same-repo PRs only: fork PRs can't dispatch workflows from a reply, so comment `@gradiated-review` instead.
  - **Accepting a finding:** a reply such as "accepting this risk", "ignore this", "won't fix" or "leaving as is" from an owner, member or collaborator settles the finding on that PR, at every severity. The reviewer picks out the accepting words; the runner confirms they are in such a person's own reply (not in text they quote) and records the finding as withdrawn and accepted, whatever the reviewer's own verdict. That thread isn't re-checked and stops blocking for good, so to hold the PR after that, request changes. If a re-check answers an acceptance and the finding still blocks, reply again to accept it. A claimed fix, a dispute or an unclear reply isn't an acceptance and is checked as above; when a P0/P1 still stands, the answer ends with the reply that would accept it. An outside contributor can't accept a finding, even on their own PR. A reply over 2,000 characters doesn't count either, as its end isn't read and could take the acceptance back.
  - Review summaries note how much of this was considered, Claude's only when it had findings to check, and someone who can decide has posted or a P0/P1 it could repeat is waiting for an answer. If the context is too large, other posts and findings are left out first, then uncleared P0/P1 findings, answered findings and replies are shortened. A reply with a decision by someone who can make one is never shortened, nor is any PR comment or review summary by such a person. If that isn't enough, answered findings are left out, then decisions and those comments, then uncleared P0/P1 findings, the oldest of each first. So a comment that accepts a finding is never shown without the later comments that could take it back. If it can't be fetched, the reviews run without it, and Claude's findings aren't checked against it.
  - **Cost:** the log of a review job gives the tokens that Codex's review and each check by Claude used, and the check's cost in dollars. Codex's `input_tokens` includes the cached ones; Claude's doesn't.
- **Same-repository approval gate:** `gate` waits for both reviewers and posts `APPROVE` when both pass with zero unaddressed blocking (`P0`/`P1`) findings (advisory findings and unresolved advisory threads do not block approval), every earlier blocking finding is followed by a later clean review from that reviewer, was withdrawn or lowered below P1 by a re-check in its thread, or had its review thread resolved by a trusted collaborator, and neither reviewer failed on `head`. While P0/P1 findings on the latest commit hold it up, its comment links each one (to its thread, or to the review summary for one without a thread) and is edited in place as they're cleared; it posts a new comment only when the outstanding items change.
- **Commands:** Comment `@gradiated-review` or `/review` (with write access) to re-check resolved findings or retry a missing or failed review. Comment `/rereview`, `@gradiated-review rereview`, or `/review --force` to force both reviewers to re-run on the current commit even when all threads are resolved.
