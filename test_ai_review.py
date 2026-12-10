"""Offline unit and integration tests for tools/ci/ai_review.py and ai-review-gate.yml."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import ai_review  # noqa: E402

HEAD = "a" * 40
MID = "d" * 40
OLD = "b" * 40
FOREIGN = "c" * 40
APP = "gradiated-review"
APP_BOT = f"{APP}[bot]"

FAKE_GH = r'''#!/usr/bin/env python3
import json, pathlib, sys

fixture = json.loads(pathlib.Path("fixture.json").read_text())
args = sys.argv[1:]
method = "GET"
fields = {}
json_body = None
endpoint = None
i = 0
while i < len(args):
    a = args[i]
    if a == "api":
        i += 1
        continue
    if a in ("--paginate", "--slurp"):
        i += 1
        continue
    if a == "-X":
        method = args[i + 1]
        i += 2
        continue
    if a in ("-f", "-F"):
        k, v = args[i + 1].split("=", 1)
        fields[k] = v
        i += 2
        continue
    if a == "--input":
        src = args[i + 1]
        json_body = json.loads(sys.stdin.read() if src == "-" else pathlib.Path(src).read_text())
        i += 2
        continue
    if endpoint is None:
        endpoint = a
    i += 1

if method == "GET" and (fields or json_body is not None) and endpoint != "graphql":
    method = "POST"

def record(kind):
    log = pathlib.Path("writes.json")
    rows = json.loads(log.read_text()) if log.exists() else []
    entry = {"kind": kind, "endpoint": endpoint, "method": method}
    if fields:
        entry.update(fields)
    if json_body is not None:
        entry["json"] = json_body
    rows.append(entry)
    log.write_text(json.dumps(rows))

if endpoint.startswith("repos/") and "/statuses/" in endpoint:
    record("status")
    print("{}")
elif endpoint.startswith("repos/") and "/collaborators/" in endpoint:
    print(json.dumps({"role_name": fixture["role"]}))
elif endpoint.endswith("/reactions"):
    record("reaction")
    print("{}")
elif endpoint.endswith("/dismissals"):
    record("dismissal")
    print("{}")
elif endpoint.endswith("/commits"):
    commits = [{"sha": sha} for sha in fixture["commits"]]
    print(json.dumps([commits]))
elif endpoint.endswith("/reviews") and method == "POST":
    if fixture.get("fail_422_inline") and json_body and json_body.get("comments"):
        sys.stderr.write("gh: Unprocessable Entity (HTTP 422)\n")
        sys.exit(1)
    record("review")
    print("{}")
elif endpoint.endswith("/reviews"):
    print(json.dumps([fixture["reviews"]]))
elif endpoint.endswith("/comments"):
    print(json.dumps([fixture["comments"]]))
elif endpoint == "graphql":
    print(json.dumps({
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "totalCount": fixture.get("thread_total", len(fixture["threads"])),
                        "nodes": [
                            {
                                "isResolved": resolved,
                                "path": path,
                                "comments": {
                                    "nodes": [
                                        {"author": {"login": author}, "body": body, "url": f"https://t/{idx}"}
                                    ]
                                },
                            }
                            for idx, (author, path, body, resolved) in enumerate(fixture["threads"])
                        ],
                    }
                }
            }
        }
    }))
elif "/pulls/" in endpoint:
    print(json.dumps({
        "state": fixture["state"],
        "draft": fixture.get("draft", False),
        "title": fixture.get("title", "Test PR"),
        "head": {
            "sha": fixture["head"],
            "repo": {"full_name": fixture.get("head_repo", "Gradiated/gradiated")},
        },
        "base": {"ref": fixture["base"], "sha": fixture.get("base_sha", "b" * 40)},
        "user": {"login": fixture["author"]},
    }))
else:
    raise SystemExit(f"Unexpected gh api call: {method} {endpoint}")
'''


def make_marker_review(
    *,
    review_id: int,
    reviewer: str,
    commit: str,
    status: str = "completed",
    blocking_count: int = 0,
    finding_count: int = 0,
    model: str = "claude-opus-5-5",
    login: str = APP_BOT,
    state: str = "COMMENTED",
) -> dict:
    marker = ai_review.make_review_marker(
        reviewer=reviewer,
        commit=commit,
        model=model,
        status=status,
        blocking_count=blocking_count,
        finding_count=finding_count,
    )
    return {
        "id": review_id,
        "user": {"login": login},
        "state": state,
        "commit_id": commit,
        "body": f"**{reviewer} review**\n\n{marker}",
    }


class ParserTests(unittest.TestCase):
    def test_parse_claude_findings_and_severity_mapping(self):
        payload = {
            "is_error": False,
            "subtype": "success",
            "result": (
                "Reviewed the diff.\n\n```json\n"
                + json.dumps(
                    [
                        {
                            "file": "/repo/src/auth.py",
                            "line": 42,
                            "summary": "Missing token expiry check. Fix: verify exp claim.",
                            "failure_scenario": "Expired JWT is accepted.",
                            "severity": "important",
                        },
                        {
                            "file": "./src/util.py",
                            "line": 10,
                            "summary": "Old helper swallows ValueError. Fix: log error.",
                            "failure_scenario": "Silent fallback.",
                            "severity": "pre_existing",
                        },
                        {
                            "file": "docs/README.md",
                            "line": 5,
                            "summary": "Minor wording nit. Fix: tighten phrasing.",
                            "failure_scenario": "Slightly ambiguous.",
                            "severity": "nit",
                        },
                        {
                            "file": "src/new.py",
                            "line": 7,
                            "summary": "Unknown severity must fail closed.",
                            "failure_scenario": "Crash.",
                            "severity": "weird_label",
                        },
                    ]
                )
                + "\n```"
            ),
        }
        parsed = ai_review.parse_claude_output(json.dumps(payload), repo_root="/repo")
        self.assertEqual([f["severity"] for f in parsed["findings"]], ["P1", "P2", "P3", "P1"])
        self.assertEqual(parsed["findings"][0]["file"], "src/auth.py")
        self.assertEqual(parsed["findings"][1]["file"], "src/util.py")
        self.assertIn("**Failure scenario:** Expired JWT is accepted.", parsed["findings"][0]["body"])

    def test_parse_claude_clean_prose_and_empty_array(self):
        clean_prose = json.dumps(
            {"is_error": False, "subtype": "success", "result": "Checked all files. Code review found no issues."}
        )
        self.assertEqual(ai_review.parse_claude_output(clean_prose)["findings"], [])

        clean_array = json.dumps({"is_error": False, "subtype": "success", "result": "```json\n[]\n```"})
        self.assertEqual(ai_review.parse_claude_output(clean_array)["findings"], [])

    def test_parse_claude_errors_raise(self):
        for bad in (
            "",
            "not json",
            json.dumps({"is_error": True, "subtype": "error", "result": "boom"}),
            json.dumps({"is_error": False, "subtype": "error_max_turns", "result": "partial"}),
            json.dumps({"is_error": False, "subtype": "success", "result": "Authentication failed"}),
            json.dumps({"is_error": False, "subtype": "success", "result": "Random text with no verdict"}),
        ):
            with self.subTest(bad=bad[:40]):
                with self.assertRaises(ai_review.ReviewParseError):
                    ai_review.parse_claude_output(bad)

    def test_parse_codex_findings_and_paths(self):
        raw = (
            "Found two issues.\n\n"
            "Review comment:\n\n"
            "- [P1] Avoid nil dereference on empty config — /work/repo/server/main.go:88-92\n"
            "  When config is omitted, cfg is nil and panics on access.\n"
            "  Guard cfg before dereferencing.\n\n"
            "- [P3] Mark internal link — /work/repo/docs/guide.mdx:20-20\n"
            "  Use PrivateLink for internal URLs.\n"
        )
        parsed = ai_review.parse_codex_output(raw, repo_root="/work/repo")
        self.assertEqual(parsed["summary"], "Found two issues.")
        self.assertEqual(len(parsed["findings"]), 2)
        f0, f1 = parsed["findings"]
        self.assertEqual((f0["severity"], f0["file"], f0["start_line"], f0["line"]), ("P1", "server/main.go", 88, 92))
        self.assertIn("Guard cfg before dereferencing.", f0["body"])
        self.assertEqual((f1["severity"], f1["file"], f1["start_line"], f1["line"]), ("P3", "docs/guide.mdx", 20, 20))

    def test_parse_codex_safety_net_captures_unparsed_blocking_tag(self):
        raw = "Found a [P1] race condition in worker.py line 12 that drops writes."
        parsed = ai_review.parse_codex_output(raw)
        self.assertEqual(len(parsed["findings"]), 1)
        self.assertEqual(parsed["findings"][0]["severity"], "P1")

    def test_parse_codex_clean_and_errors(self):
        for clean_text in (
            "Patch looks solid. No issues found.",
            "Patch is correct.",
            "No actionable defect was found in the caller: YAML parsing passed.",
            "The only change is the reusable workflow's pinned SHA; its inputs and permissions are unchanged.",
        ):
            with self.subTest(clean=clean_text):
                self.assertEqual(ai_review.parse_codex_output(clean_text)["findings"], [])
        for bad in (
            "",
            "Authentication failed: invalid API key",
            "I only inspected the first file before running out of time.",
            "Reviewed part of the diff and stopped early.",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ai_review.ReviewParseError):
                    ai_review.parse_codex_output(bad)

    def test_review_marker_rejects_gate_comments_and_embedded_markers(self):
        valid = ai_review.make_review_marker(
            reviewer="claude",
            commit=HEAD,
            model="claude-opus-5-5",
            status="completed",
            blocking_count=0,
            finding_count=0,
        )
        self.assertIsNotNone(ai_review.parse_review_marker(f"Summary\n\n{valid}"))
        # Embedded inside a gate comment must be rejected.
        gate_body = f"**Not approved yet.**\n\n- Open thread: {valid}\n\n<!-- gradiated-review-state:deadbeef -->"
        self.assertIsNone(ai_review.parse_review_marker(gate_body))
        # Not on the terminal non-empty line must be rejected.
        self.assertIsNone(ai_review.parse_review_marker(f"{valid}\nTrailing text"))

    def test_diff_hunk_parsing_and_inline_placement(self):
        diff = (
            "diff --git a/app.py b/app.py\n"
            "index 111..222 100644\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -10,3 +10,5 @@ def f():\n"
            " ctx10\n"
            "+added11\n"
            "+added12\n"
            "-removed\n"
            " ctx13\n"
        )
        hunks = ai_review.parse_diff_right_lines(diff)
        self.assertEqual(hunks, {"app.py": [[10, 11, 12, 13]]})

        # Multi-line inside hunk
        placed = ai_review.place_finding_inline({"file": "app.py", "start_line": 11, "line": 12}, hunks)
        self.assertEqual(placed, {"path": "app.py", "line": 12, "side": "RIGHT", "start_line": 11, "start_side": "RIGHT"})

        # start_line outside hunk -> clamped to single line
        clamped = ai_review.place_finding_inline({"file": "app.py", "start_line": 2, "line": 12}, hunks)
        self.assertEqual(clamped, {"path": "app.py", "line": 12, "side": "RIGHT"})

        # Completely outside hunk -> None (goes into review body)
        self.assertIsNone(ai_review.place_finding_inline({"file": "app.py", "start_line": 50, "line": 50}, hunks))
        self.assertIsNone(ai_review.place_finding_inline({"file": "other.py", "start_line": 1, "line": 1}, hunks))


class WorkflowIntegrationTests(unittest.TestCase):
    def _run_cmd(self, cmd_args, fixture, extra_env=None):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "fixture.json").write_text(json.dumps(fixture))
            gh = directory / "gh"
            gh.write_text(FAKE_GH)
            gh.chmod(0o755)
            out_file = directory / "github_output"
            out_file.touch()
            env = dict(
                os.environ,
                PATH=tmp + os.pathsep + os.environ["PATH"],
                REPO="Gradiated/gradiated",
                PR="42",
                RUN_URL="https://example.test/runs/1",
                GH_TOKEN="app-token",
                STATUS_TOKEN="status-token",
                APP_SLUG=APP,
                GITHUB_OUTPUT=str(out_file),
            )
            if extra_env:
                env.update(extra_env)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "ai_review.py"), *cmd_args],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            outputs = {}
            for line in out_file.read_text().splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    outputs[k] = v
            writes_path = directory / "writes.json"
            writes = json.loads(writes_path.read_text()) if writes_path.exists() else []
            return outputs, writes

    def _base_fixture(self, **overrides):
        base = {
            "state": "open",
            "draft": False,
            "title": "Add feature",
            "head": HEAD,
            "base": "main",
            "base_sha": OLD,
            "author": "joshsny",
            "head_repo": "Gradiated/gradiated",
            "role": "write",
            "commits": [OLD, MID, HEAD],
            "reviews": [],
            "comments": [],
            "threads": [],
        }
        base.update(overrides)
        return base

    # --- prepare tests ---

    def test_prepare_runs_both_reviewers_for_fresh_pr(self):
        out, writes = self._run_cmd(
            ["prepare"],
            self._base_fixture(),
            {"EVENT": "pull_request_target"},
        )
        self.assertEqual(out["run_gate"], "true")
        self.assertEqual(out["run_claude"], "true")
        self.assertEqual(out["run_codex"], "true")
        self.assertEqual(writes[0]["kind"], "status")
        self.assertEqual(writes[0]["state"], "pending")

    def test_prepare_skips_draft_and_fork_on_pull_request_target(self):
        out, writes = self._run_cmd(
            ["prepare"],
            self._base_fixture(draft=True),
            {"EVENT": "pull_request_target"},
        )
        self.assertEqual((out["run_gate"], out["run_claude"], out["run_codex"]), ("false", "false", "false"))
        self.assertEqual(writes, [])

        out_fork, writes_fork = self._run_cmd(
            ["prepare"],
            self._base_fixture(head_repo="external/gradiated"),
            {"EVENT": "pull_request_target"},
        )
        self.assertEqual((out_fork["run_gate"], out_fork["run_claude"], out_fork["run_codex"]), ("false", "false", "false"))
        self.assertEqual(writes_fork[0]["kind"], "status")
        self.assertIn("Fork PR", writes_fork[0]["description"])

    def test_prepare_writer_comment_retries_only_missing_reviewer_unless_force(self):
        fixture = self._base_fixture(
            head_repo="external/gradiated",
            reviews=[make_marker_review(review_id=1, reviewer="claude", commit=HEAD)],
        )
        out, writes = self._run_cmd(
            ["prepare"],
            fixture,
            {
                "EVENT": "issue_comment",
                "COMMENTER": "joshsny",
                "COMMENTER_TYPE": "User",
                "COMMENT_ID": "99",
                "COMMENT_BODY": "@gradiated-review",
            },
        )
        self.assertEqual((out["run_claude"], out["run_codex"], out["run_gate"]), ("false", "true", "true"))
        self.assertEqual(writes[0]["kind"], "reaction")

        out_force, _ = self._run_cmd(
            ["prepare"],
            fixture,
            {
                "EVENT": "issue_comment",
                "COMMENTER": "joshsny",
                "COMMENTER_TYPE": "User",
                "COMMENT_ID": "100",
                "COMMENT_BODY": "/review --force",
            },
        )
        self.assertEqual((out_force["run_claude"], out_force["run_codex"]), ("true", "true"))

    def test_prepare_ignores_non_writer_comment(self):
        out, writes = self._run_cmd(
            ["prepare"],
            self._base_fixture(role="read"),
            {
                "EVENT": "issue_comment",
                "COMMENTER": "stranger",
                "COMMENTER_TYPE": "User",
                "COMMENT_ID": "99",
                "COMMENT_BODY": "@gradiated-review",
            },
        )
        self.assertEqual((out["run_gate"], out["run_claude"], out["run_codex"]), ("false", "false", "false"))
        self.assertEqual(writes, [])

    def test_prepare_gate_only_mode_skips_llms(self):
        out, writes = self._run_cmd(
            ["prepare"],
            self._base_fixture(),
            {"EVENT": "workflow_dispatch", "MODE": "gate-only"},
        )
        self.assertEqual((out["run_gate"], out["run_claude"], out["run_codex"]), ("true", "false", "false"))
        self.assertEqual(writes, [])

    def test_prepare_selects_incremental_base_only_when_no_unaddressed_blocker(self):
        # Claude passed MID cleanly -> incremental from MID; Codex had a P1 on MID -> full diff ('')!
        p1_badge = ai_review.BADGES["P1"]
        fixture = self._base_fixture(
            reviews=[
                make_marker_review(review_id=1, reviewer="claude", commit=MID, blocking_count=0),
                make_marker_review(review_id=2, reviewer="codex", commit=MID, blocking_count=1, finding_count=1, model="gpt-6.2-sol"),
            ],
            comments=[
                {
                    "pull_request_review_id": 2,
                    "user": {"login": APP_BOT},
                    "in_reply_to_id": None,
                    "original_commit_id": MID,
                    "body": f"**<sub><sub>{p1_badge}</sub></sub> [Codex] Bug**",
                }
            ],
        )
        out, _ = self._run_cmd(["prepare"], fixture, {"EVENT": "pull_request_target"})
        self.assertEqual((out["run_claude"], out["run_codex"]), ("true", "true"))
        self.assertEqual(out["claude_review_base"], MID)
        self.assertEqual(out["codex_review_base"], "")

        # With --force, both run full diffs ('').
        out_force, _ = self._run_cmd(["prepare"], fixture, {"EVENT": "workflow_dispatch", "FORCE": "true"})
        self.assertEqual((out_force["claude_review_base"], out_force["codex_review_base"]), ("", ""))

    def test_build_review_submission_formats_incremental_header(self):
        primary, _ = ai_review.build_review_submission(
            {
                "reviewer": "claude",
                "model": "claude-opus-5-5",
                "commit": HEAD,
                "review_base": MID,
                "incremental": True,
                "status": "completed",
                "summary": "Clean follow-up commit.",
                "error": None,
                "findings": [],
            },
            {},
            "https://example.test/runs/1",
        )
        self.assertIn(f"incremental `{MID[:7]}..{HEAD[:7]}`", primary["body"])

    # --- post-review tests ---

    def test_post_review_falls_back_to_body_only_on_422(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_path = Path(tmp) / "res.json"
            diff_path = Path(tmp) / "diff.json"
            result_path.write_text(
                json.dumps(
                    {
                        "reviewer": "claude",
                        "model": "claude-opus-5-5",
                        "commit": HEAD,
                        "status": "completed",
                        "summary": "Found one bug.",
                        "error": None,
                        "findings": [
                            {
                                "severity": "P1",
                                "raw_severity": "important",
                                "title": "Null deref",
                                "file": "app.py",
                                "start_line": 11,
                                "line": 11,
                                "body": "Fix it.",
                            }
                        ],
                    }
                )
            )
            diff_path.write_text(json.dumps({"app.py": [[10, 11, 12]]}))
            _, writes = self._run_cmd(
                [
                    "post-review",
                    "--reviewer",
                    "claude",
                    "--head-sha",
                    HEAD,
                    "--model",
                    "claude-opus-5-5",
                    "--result",
                    str(result_path),
                    "--diff-lines",
                    str(diff_path),
                ],
                self._base_fixture(fail_422_inline=True),
            )
            self.assertEqual(len(writes), 1)
            posted = writes[0]["json"]
            self.assertNotIn("comments", posted)
            self.assertIn("Null deref", posted["body"])
            self.assertIn('"blocking_count":1', posted["body"])

    # --- evaluate-gate tests ---

    def test_requires_both_claude_and_codex_before_approving(self):
        # Claude alone -> pending, no approval
        _, writes_c = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(reviews=[make_marker_review(review_id=1, reviewer="claude", commit=HEAD)]),
        )
        self.assertEqual(writes_c[0]["state"], "pending")
        self.assertEqual(writes_c[1]["event"], "COMMENT")
        self.assertIn("Waiting for a passing Codex review", writes_c[1]["body"])

        # Codex alone -> pending, no approval
        _, writes_x = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(reviews=[make_marker_review(review_id=1, reviewer="codex", commit=HEAD, model="gpt-6.2-sol")]),
        )
        self.assertEqual(writes_x[0]["state"], "pending")
        self.assertEqual(writes_x[1]["event"], "COMMENT")
        self.assertIn("Waiting for a passing Claude review", writes_x[1]["body"])

        # Both pass -> success + APPROVE!
        _, writes_both = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=HEAD, model="claude-opus-5-5"),
                    make_marker_review(review_id=2, reviewer="codex", commit=HEAD, model="gpt-6.2-sol"),
                ]
            ),
        )
        self.assertEqual(writes_both[0]["state"], "success")
        self.assertEqual(writes_both[1]["event"], "APPROVE")
        self.assertIn("Claude (`claude-opus-5-5`) reviewed", writes_both[1]["body"])
        self.assertIn("Codex (`gpt-6.2-sol`) reviewed", writes_both[1]["body"])

    def test_blocking_finding_requires_newer_clean_review_from_same_reviewer(self):
        p1_badge = ai_review.BADGES["P1"]
        # P1 on OLD, resolved thread, no newer clean Claude review -> blocked
        _, writes_blocked = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=OLD, blocking_count=1, finding_count=1),
                    make_marker_review(review_id=2, reviewer="codex", commit=HEAD, model="gpt-6.2-sol"),
                ],
                comments=[
                    {"pull_request_review_id": 1, "user": {"login": APP_BOT}, "in_reply_to_id": None, "original_commit_id": OLD, "body": f"**<sub><sub>{p1_badge}</sub></sub> [Claude] Bug**"}
                ],
                threads=[(APP, "x.py", f"**<sub><sub>{p1_badge}</sub></sub> [Claude] Bug**", True)],
            ),
        )
        self.assertEqual(writes_blocked[0]["state"], "failure")
        self.assertEqual(writes_blocked[1]["event"], "COMMENT")
        self.assertIn("Waiting for a clean Claude review of the latest fix", writes_blocked[1]["body"])

        # Same-commit clean marker does NOT clear P1 on OLD
        _, writes_same = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=OLD, blocking_count=1, finding_count=1),
                    make_marker_review(review_id=2, reviewer="claude", commit=OLD, blocking_count=0, finding_count=0),
                    make_marker_review(review_id=3, reviewer="codex", commit=HEAD, model="gpt-6.2-sol"),
                ],
                threads=[(APP, "x.py", f"**<sub><sub>{p1_badge}</sub></sub> [Claude] Bug**", True)],
            ),
        )
        self.assertEqual(writes_same[1]["event"], "COMMENT")

        # Newer commit (HEAD) clean Claude review clears OLD P1 and approves!
        _, writes_fixed = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=OLD, blocking_count=1, finding_count=1),
                    make_marker_review(review_id=2, reviewer="claude", commit=HEAD, blocking_count=0, finding_count=0),
                    make_marker_review(review_id=3, reviewer="codex", commit=HEAD, model="gpt-6.2-sol"),
                ],
                threads=[(APP, "x.py", f"**<sub><sub>{p1_badge}</sub></sub> [Claude] Bug**", True)],
            ),
        )
        self.assertEqual(writes_fixed[0]["state"], "success")
        self.assertEqual(writes_fixed[1]["event"], "APPROVE")
        self.assertIn(f"Earlier Claude P0/P1 findings on `{OLD}` were followed by a clean Claude review", writes_fixed[1]["body"])

    def test_forged_markers_from_humans_or_other_bots_are_ignored(self):
        _, writes = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=HEAD, login="joshsny"),
                    make_marker_review(review_id=2, reviewer="codex", commit=HEAD, login="other-bot[bot]"),
                ]
            ),
        )
        self.assertEqual(writes[0]["state"], "pending")
        self.assertEqual(writes[1]["event"], "COMMENT")

    def test_p2_p3_and_unresolved_comments_do_not_block_approval(self):
        p2_badge = ai_review.BADGES["P2"]
        p3_badge = ai_review.BADGES["P3"]
        _, writes = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=HEAD, blocking_count=0, finding_count=1),
                    make_marker_review(review_id=2, reviewer="codex", commit=HEAD, blocking_count=0, finding_count=1, model="gpt-6.2-sol"),
                ],
                comments=[
                    {
                        "pull_request_review_id": 1,
                        "user": {"login": APP_BOT},
                        "in_reply_to_id": None,
                        "original_commit_id": HEAD,
                        "body": f"**<sub><sub>{p2_badge}</sub></sub> [Claude] Medium suggestion**",
                    },
                    {
                        "pull_request_review_id": 2,
                        "user": {"login": APP_BOT},
                        "in_reply_to_id": None,
                        "original_commit_id": HEAD,
                        "body": f"**<sub><sub>{p3_badge}</sub></sub> [Codex] Minor nit**",
                    },
                ],
                threads=[
                    (APP, "x.py", f"**<sub><sub>{p2_badge}</sub></sub> [Claude] Medium suggestion**", False),
                    (APP, "y.py", f"**<sub><sub>{p3_badge}</sub></sub> [Codex] Minor nit**", False),
                    ("joshsny", "z.py", "Unresolved human comment", False),
                ],
            ),
        )
        self.assertEqual(writes[0]["state"], "success")
        self.assertEqual(writes[1]["event"], "APPROVE")

    def test_failed_reviewer_job_dismisses_stale_approval(self):
        _, writes = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=OLD),
                    make_marker_review(review_id=2, reviewer="codex", commit=OLD, model="gpt-6.2-sol"),
                    {"id": 3, "user": {"login": APP_BOT}, "state": "APPROVED", "commit_id": OLD, "body": "**Approved.**"},
                    make_marker_review(review_id=4, reviewer="codex", commit=HEAD, status="failed", model="gpt-6.2-sol"),
                ]
            ),
            {"CODEX_JOB_RESULT": "failure"},
        )
        kinds = [w["kind"] for w in writes]
        self.assertIn("dismissal", kinds)
        self.assertEqual(writes[0]["state"], "failure")
        self.assertEqual([w for w in writes if w["kind"] == "review"][-1]["event"], "COMMENT")

    def test_gate_comment_deduplication_ignores_reviewer_comments(self):
        fixture = self._base_fixture(
            reviews=[
                make_marker_review(review_id=1, reviewer="claude", commit=HEAD),
            ],
        )
        _, first_writes = self._run_cmd(["evaluate-gate"], fixture)
        gate_body = [w for w in first_writes if w["kind"] == "review"][-1]["body"]

        # Even if a reviewer comment was posted AFTER the gate comment, deduplication still matches the gate comment!
        fixture["reviews"].append(
            {"id": 3, "user": {"login": APP_BOT}, "state": "COMMENTED", "commit_id": HEAD, "body": gate_body}
        )
        fixture["reviews"].append(make_marker_review(review_id=4, reviewer="claude", commit=HEAD))
        _, second_writes = self._run_cmd(["evaluate-gate"], fixture)
        self.assertEqual([w for w in second_writes if w["kind"] == "review"], [])

        # Explicit @gradiated-review request still reposts.
        _, requested_writes = self._run_cmd(["evaluate-gate"], fixture, {"REQUESTED": "true"})
        self.assertEqual(len([w for w in requested_writes if w["kind"] == "review"]), 1)

    def test_legacy_codex_connector_p1_carried_forward_until_newer_commit(self):
        p1_badge = ai_review.BADGES["P1"]
        legacy_comment = {
            "pull_request_review_id": 99,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "in_reply_to_id": None,
            "original_commit_id": HEAD,
            "body": f"**<sub><sub>{p1_badge}</sub></sub> Fix race**",
        }
        # Clean review on the SAME commit as legacy P1 must NOT approve.
        _, writes_same = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=HEAD),
                    make_marker_review(review_id=2, reviewer="codex", commit=HEAD, model="gpt-6.2-sol"),
                ],
                comments=[legacy_comment],
                threads=[("chatgpt-codex-connector", "x.py", legacy_comment["body"], True)],
            ),
        )
        self.assertEqual(writes_same[0]["state"], "failure")
        self.assertEqual(writes_same[1]["event"], "COMMENT")

        # Clean Codex review on HEAD clears legacy P1 on OLD!
        legacy_old = {**legacy_comment, "original_commit_id": OLD}
        _, writes_newer = self._run_cmd(
            ["evaluate-gate"],
            self._base_fixture(
                reviews=[
                    make_marker_review(review_id=1, reviewer="claude", commit=HEAD),
                    make_marker_review(review_id=2, reviewer="codex", commit=HEAD, model="gpt-6.2-sol"),
                ],
                comments=[legacy_old],
                threads=[("chatgpt-codex-connector", "x.py", legacy_old["body"], True)],
            ),
        )
        self.assertEqual(writes_newer[0]["state"], "success")
        self.assertEqual(writes_newer[1]["event"], "APPROVE")

    def test_workflow_security_and_parallel_invariants(self):
        workflow = (ROOT / ".github/workflows/review.yml").read_text()
        runner = (ROOT / "ai_review.py").read_text()
        self.assertIn("workflow_call:", workflow)
        self.assertIn("tags: tag:ai-review", workflow)
        self.assertIn("github.event.comment.user.type == 'User'", workflow)
        self.assertIn("needs: [prepare, claude-review, codex-review]", workflow)
        self.assertIn("chmod -R a-w pr-checkout", workflow)
        self.assertIn("job.workflow_sha", workflow)
        self.assertNotIn("Bash(git branch*)", runner)
        # Ensure LLM execution steps do not receive GitHub App private key or GH_TOKEN.
        for step_name in ("- name: Run Claude /code-review", "- name: Run Codex exec review"):
            block = workflow.split(step_name, 1)[1].split("- name:", 1)[0]
            self.assertNotIn("AI_REVIEW_APP_PRIVATE_KEY", block)
            self.assertNotIn("GH_TOKEN", block)
            self.assertNotIn("github.token", block)


if __name__ == "__main__":
    unittest.main()
