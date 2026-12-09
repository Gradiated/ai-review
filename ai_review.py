#!/usr/bin/env python3
"""Run Claude Code and Codex PR reviews via the Internal AI Gateway and evaluate the approval gate.

All subcommands use only the Python standard library and the `gh`, `git`, `claude`, `codex`,
and `tailscale` CLIs so the workflow stays self-contained across repositories.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

REVIEWERS = ("claude", "codex")
REVIEWER_LABELS = {"claude": "Claude", "codex": "Codex"}
BLOCKING_SEVERITIES = {"P0", "P1"}

REVIEW_MARKER_PREFIX = "<!-- gradiated-ai-review:v1 "
REVIEW_MARKER_RE = re.compile(r"<!-- gradiated-ai-review:v1 (\{.*?\}) -->")
GATE_STATE_PREFIX = "<!-- gradiated-review-state:"
BLOCKING_BADGE_RE = re.compile(r"!\[P[01] Badge\]")
BADGE_SEVERITY_RE = re.compile(r"!\[(P[01]) Badge\]")
BADGE_TITLE_RE = re.compile(r"</sub></sub>\s*(?:\[(?:Claude|Codex)\]\s*)?([^\*\n]+)")

BADGES = {
    "P0": "![P0 Badge](https://img.shields.io/badge/P0-red?style=flat)",
    "P1": "![P1 Badge](https://img.shields.io/badge/P1-orange?style=flat)",
    "P2": "![P2 Badge](https://img.shields.io/badge/P2-yellow?style=flat)",
    "P3": "![P3 Badge](https://img.shields.io/badge/P3-lightgrey?style=flat)",
}

CLAUDE_SEVERITY_MAP = {
    "p0": "P0",
    "critical": "P0",
    "p1": "P1",
    "important": "P1",
    "high": "P1",
    "bug": "P1",
    "blocker": "P1",
    "p2": "P2",
    "pre_existing": "P2",
    "pre-existing": "P2",
    "medium": "P2",
    "moderate": "P2",
    "p3": "P3",
    "nit": "P3",
    "low": "P3",
    "minor": "P3",
    "info": "P3",
    "style": "P3",
}

CODEX_BULLET_RE = re.compile(
    r"^\s*[-*]\s+(?:\*\*)?\[(P[0-3])\](?:\*\*)?\s+(.*?)\s+[—–-]{1,2}\s+`?([^`\n]+?):(\d+)(?:-(\d+))?`?\s*$"
)
CODEX_REVIEW_HEADER_RE = re.compile(
    r"^\s*(?:Full\s+)?Review comments?:\s*$", re.IGNORECASE | re.MULTILINE
)
CLAUDE_CLEAN_RE = re.compile(
    r"(?:code review found no issues|no (?:genuine )?(?:bugs|issues|findings)|returning an empty array)",
    re.IGNORECASE,
)
CLAUDE_REFUSAL_RE = re.compile(
    r"(?:cannot review|unable to review|failed to run|authentication failed|invalid api key)",
    re.IGNORECASE,
)
CODEX_CLEAN_RE = re.compile(
    r"(?:patch is correct|"
    r"no (?:major |blocking |genuine |actionable |significant |critical )?"
    r"(?:issues?|bugs?|problems?|findings?|defects?|concerns?|review comments?)(?:\s+(?:were|was)?\s*(?:found|identified|detected))?|"
    r"(?:didn't|did not) find any (?:major |blocking |actionable )?(?:issues?|bugs?|problems?|findings?|defects?)|"
    r"looks good|nothing to report|lgtm|no changes needed)",
    re.IGNORECASE,
)
CODEX_REFUSAL_RE = re.compile(
    r"(?:authentication failed|invalid api key|unable to review|cannot review|failed to connect|"
    r"ran out of time|running out of time|could not complete|incomplete review|timed out)",
    re.IGNORECASE,
)
LEGACY_CODEX_BOT = "chatgpt-codex-connector[bot]"
HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


class ReviewParseError(ValueError):
    """Raised when reviewer output cannot be parsed reliably."""


def normalize_path(path: str, repo_root: str = "") -> str:
    value = path.strip().strip("`").strip()
    if repo_root:
        root = repo_root.rstrip("/") + "/"
        if value.startswith(root):
            value = value[len(root) :]
    if value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _first_sentence(text: str, limit: int = 100) -> str:
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return "Review finding"
    match = re.match(r"^(.+?[.!?])(?:\s|$)", cleaned)
    sentence = match.group(1) if match else cleaned
    if len(sentence) <= limit:
        return sentence
    return sentence[: limit - 1].rstrip() + "…"


def _extract_json_arrays(text: str) -> list[list[Any]]:
    arrays: list[list[Any]] = []
    for match in re.finditer(r"```(?:json)?\s*\n([\s\S]*?)```", text, re.IGNORECASE):
        block = match.group(1).strip()
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            arrays.append(parsed)
    if arrays:
        return arrays

    stripped = text.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [parsed]
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(text):
        pos = text.find("[", idx)
        if pos == -1:
            break
        try:
            parsed, end = decoder.raw_decode(text, pos)
            if isinstance(parsed, list):
                arrays.append(parsed)
            idx = end
        except json.JSONDecodeError:
            idx = pos + 1
    return arrays


def parse_claude_output(raw_stdout: str, repo_root: str = "") -> dict[str, Any]:
    """Parse `claude --output-format json` output from `/code-review`."""
    raw = raw_stdout.strip()
    if not raw:
        raise ReviewParseError("Claude produced empty output.")

    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReviewParseError(f"Claude JSON envelope could not be decoded: {exc}") from exc

    if not isinstance(envelope, dict):
        raise ReviewParseError("Claude JSON envelope is not an object.")
    if envelope.get("is_error"):
        raise ReviewParseError(f"Claude reported an error: {envelope.get('result') or envelope}")
    subtype = envelope.get("subtype")
    if subtype not in (None, "success"):
        raise ReviewParseError(f"Claude did not complete successfully (subtype={subtype!r}).")

    result_text = envelope.get("result")
    if not isinstance(result_text, str) or not result_text.strip():
        raise ReviewParseError("Claude returned an empty review result.")

    arrays = _extract_json_arrays(result_text)
    findings_raw: list[Any] | None = None
    for candidate in reversed(arrays):
        if not candidate or all(isinstance(item, dict) and "summary" in item for item in candidate):
            findings_raw = candidate
            break

    if findings_raw is None:
        if CLAUDE_REFUSAL_RE.search(result_text):
            raise ReviewParseError(f"Claude could not complete review: {result_text[:300]}")
        if CLAUDE_CLEAN_RE.search(result_text):
            return {"summary": result_text.strip(), "findings": []}
        raise ReviewParseError(
            "Claude output contained neither a structured findings array nor an explicit clean result."
        )

    findings: list[dict[str, Any]] = []
    for item in findings_raw:
        if not isinstance(item, dict):
            raise ReviewParseError("Claude findings array contained a non-object entry.")
        raw_sev = str(item.get("severity") or "").strip().lower()
        severity = CLAUDE_SEVERITY_MAP.get(raw_sev, "P1")  # Fail closed on unknown severities.
        file_path = normalize_path(str(item.get("file") or ""), repo_root=repo_root)
        try:
            line = int(item.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        try:
            start_line = int(item.get("start_line") or line)
        except (TypeError, ValueError):
            start_line = line
        summary_text = str(item.get("summary") or "").strip()
        failure_scenario = str(item.get("failure_scenario") or "").strip()
        title = str(item.get("title") or "").strip() or _first_sentence(summary_text)
        body_parts = [summary_text] if summary_text else []
        if failure_scenario:
            body_parts.append(f"**Failure scenario:** {failure_scenario}")
        findings.append(
            {
                "severity": severity,
                "raw_severity": raw_sev or "unknown",
                "title": title,
                "file": file_path,
                "start_line": max(start_line, 0),
                "line": max(line, 0),
                "body": "\n\n".join(body_parts) or title,
            }
        )

    # Keep any brief preamble before the JSON block as summary.
    summary = re.split(r"```(?:json)?\s*\n", result_text, maxsplit=1)[0].strip()
    if not summary:
        if findings:
            blocking = sum(1 for f in findings if f["severity"] in BLOCKING_SEVERITIES)
            summary = f"Found {len(findings)} issue(s) ({blocking} blocking)."
        else:
            summary = "Code review found no issues."

    return {"summary": summary, "findings": findings}


def parse_codex_output(raw_text: str, repo_root: str = "") -> dict[str, Any]:
    """Parse `codex exec review` final message text into structured findings."""
    text = raw_text.strip()
    if not text:
        raise ReviewParseError("Codex produced empty review output.")

    lines = text.splitlines()
    findings: list[dict[str, Any]] = []
    preamble_lines: list[str] = []
    in_findings = False
    current: dict[str, Any] | None = None
    body_lines: list[str] = []

    def flush_current() -> None:
        nonlocal current, body_lines
        if current is None:
            return
        body = "\n".join(line.strip() for line in body_lines).strip()
        current["body"] = body or current["title"]
        findings.append(current)
        current = None
        body_lines = []

    for line in lines:
        bullet = CODEX_BULLET_RE.match(line)
        if bullet:
            flush_current()
            in_findings = True
            severity, title, file_path, start_s, end_s = bullet.groups()
            start_line = int(start_s)
            end_line = int(end_s) if end_s else start_line
            current = {
                "severity": severity,
                "raw_severity": severity,
                "title": title.strip(),
                "file": normalize_path(file_path, repo_root=repo_root),
                "start_line": min(start_line, end_line),
                "line": max(start_line, end_line),
                "body": "",
            }
            continue

        if not in_findings:
            if CODEX_REVIEW_HEADER_RE.match(line):
                in_findings = True
                continue
            preamble_lines.append(line)
            continue

        if current is not None:
            if not line.strip() or line.startswith((" ", "\t")):
                body_lines.append(line)
            else:
                flush_current()
        elif line.strip():
            # Non-bullet text after Review comment: header without parsed bullets yet.
            pass

    flush_current()

    # Safety net: never let a P0/P1 mention in Codex output slip through unparsed as clean.
    blocking_mentions = re.findall(r"\[(P[01])\]", text)
    parsed_blocking = sum(1 for f in findings if f["severity"] in BLOCKING_SEVERITIES)
    if blocking_mentions and parsed_blocking == 0:
        findings.append(
            {
                "severity": "P0" if "P0" in blocking_mentions else "P1",
                "raw_severity": blocking_mentions[0],
                "title": "Unparsed blocking Codex finding",
                "file": "",
                "start_line": 0,
                "line": 0,
                "body": text,
            }
        )
    elif CODEX_REVIEW_HEADER_RE.search(text) and not findings:
        raise ReviewParseError("Codex emitted a 'Review comment:' section that could not be parsed.")
    elif not findings:
        if CODEX_REFUSAL_RE.search(text):
            raise ReviewParseError(f"Codex could not complete review: {text[:300]}")
        if not CODEX_CLEAN_RE.search(text):
            raise ReviewParseError(
                f"Codex output contained neither structured findings nor an explicit clean verdict: {text[:300]}"
            )

    summary = "\n".join(preamble_lines).strip()
    if not summary:
        if findings:
            blocking = sum(1 for f in findings if f["severity"] in BLOCKING_SEVERITIES)
            summary = f"Found {len(findings)} issue(s) ({blocking} blocking)."
        else:
            summary = text

    return {"summary": summary, "findings": findings}


def parse_diff_right_lines(diff_text: str) -> dict[str, list[list[int]]]:
    """Return per-file lists of sorted right-side line numbers for each diff hunk."""
    files: dict[str, list[list[int]]] = {}
    current_file: str | None = None
    current_hunk: list[int] | None = None
    right_line = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target == "/dev/null":
                current_file = None
            elif target.startswith("b/"):
                current_file = target[2:]
                files.setdefault(current_file, [])
            else:
                current_file = target
                files.setdefault(current_file, [])
            current_hunk = None
            continue

        if raw_line.startswith("diff --git "):
            current_hunk = None
            continue

        hunk_match = HUNK_HEADER_RE.match(raw_line)
        if hunk_match and current_file is not None:
            right_line = int(hunk_match.group(1))
            current_hunk = []
            files[current_file].append(current_hunk)
            continue

        if current_file is None or current_hunk is None:
            continue

        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            current_hunk.append(right_line)
            right_line += 1
        elif raw_line.startswith(" "):
            current_hunk.append(right_line)
            right_line += 1
        elif raw_line.startswith("-") and not raw_line.startswith("---"):
            continue

    return files


def place_finding_inline(
    finding: dict[str, Any], diff_hunks: dict[str, list[list[int]]]
) -> dict[str, Any] | None:
    """Return GitHub review inline comment payload if the finding lands in a right-side diff hunk."""
    file_path = finding.get("file") or ""
    line = int(finding.get("line") or 0)
    start_line = int(finding.get("start_line") or line)
    if not file_path or line <= 0:
        return None

    hunks = diff_hunks.get(file_path) or []
    for hunk in hunks:
        hunk_set = set(hunk)
        if line in hunk_set:
            comment: dict[str, Any] = {
                "path": file_path,
                "line": line,
                "side": "RIGHT",
            }
            if 0 < start_line < line and start_line in hunk_set:
                comment["start_line"] = start_line
                comment["start_side"] = "RIGHT"
            return comment
    return None


def format_finding_markdown(reviewer: str, finding: dict[str, Any], include_location: bool = False) -> str:
    label = REVIEWER_LABELS[reviewer]
    severity = finding["severity"]
    badge = BADGES.get(severity, BADGES["P1"])
    title = finding["title"].strip()
    header = f"**<sub><sub>{badge}</sub></sub> [{label}] {title}**"
    parts = [header]
    if include_location and finding.get("file"):
        loc = finding["file"]
        if finding.get("line"):
            start = finding.get("start_line") or finding["line"]
            if start != finding["line"]:
                loc = f"{loc}:{start}-{finding['line']}"
            else:
                loc = f"{loc}:{finding['line']}"
        parts.append(f"`{loc}`")
    body = (finding.get("body") or "").strip()
    if body:
        parts.append(body)
    return "\n\n".join(parts)


def make_review_marker(
    *,
    reviewer: str,
    commit: str,
    model: str,
    status: str,
    blocking_count: int,
    finding_count: int,
) -> str:
    payload = {
        "blocking_count": blocking_count,
        "commit": commit,
        "finding_count": finding_count,
        "model": model,
        "reviewer": reviewer,
        "status": status,
    }
    return f"<!-- gradiated-ai-review:v1 {json.dumps(payload, separators=(',', ':'), sort_keys=True)} -->"


def parse_review_marker(body: str) -> dict[str, Any] | None:
    """Parse a runner-written review marker ONLY when it is the exact terminal line of a non-gate review."""
    if not body or GATE_STATE_PREFIX in body:
        return None
    non_empty = [line.strip() for line in body.splitlines() if line.strip()]
    if not non_empty:
        return None
    match = REVIEW_MARKER_RE.fullmatch(non_empty[-1])
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("reviewer") not in REVIEWERS:
        return None
    commit = parsed.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    return parsed


def gh_api(
    endpoint: str,
    *,
    token: str,
    method: str = "GET",
    fields: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    paginate: bool = False,
    graphql_vars: dict[str, Any] | None = None,
) -> Any:
    cmd = ["gh", "api"]
    if paginate:
        cmd.append("--paginate")
        if endpoint != "graphql":
            cmd.append("--slurp")
    if method != "GET":
        cmd.extend(["-X", method])
    cmd.append(endpoint)
    for k, v in (fields or {}).items():
        cmd.extend(["-f", f"{k}={v}"])
    for k, v in (graphql_vars or {}).items():
        flag = "-F" if isinstance(v, int) else "-f"
        cmd.extend([flag, f"{k}={v}"])

    env = dict(os.environ, GH_TOKEN=token)
    stdin_data = None
    if json_body is not None:
        cmd.extend(["--input", "-"])
        stdin_data = json.dumps(json_body)

    proc = subprocess.run(cmd, env=env, input=stdin_data, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {method} {endpoint} failed ({proc.returncode}): {proc.stderr.strip()}")
    out = proc.stdout.strip()
    if not out:
        return None
    parsed = json.loads(out)
    if paginate and endpoint != "graphql" and isinstance(parsed, list):
        flattened: list[Any] = []
        for page in parsed:
            if isinstance(page, list):
                flattened.extend(page)
            else:
                flattened.append(page)
        return flattened
    return parsed


def set_commit_status(
    *,
    repo: str,
    sha: str,
    state: str,
    description: str,
    run_url: str,
    token: str,
) -> None:
    gh_api(
        f"repos/{repo}/statuses/{sha}",
        token=token,
        method="POST",
        fields={
            "state": state,
            "context": "AI review passed",
            "description": description[:140],
            "target_url": run_url,
        },
    )


def write_github_outputs(outputs: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        for k, v in outputs.items():
            print(f"{k}={v}")
        return
    with open(out_path, "a", encoding="utf-8") as handle:
        for k, v in outputs.items():
            if "\n" in v:
                delimiter = f"EOF_{hashlib.sha256(v.encode()).hexdigest()[:12]}"
                handle.write(f"{k}<<{delimiter}\n{v}\n{delimiter}\n")
            else:
                handle.write(f"{k}={v}\n")


def resolve_gateway_base_url() -> str:
    explicit = (os.environ.get("INTERNAL_AI_GATEWAY_BASE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    hostname = (os.environ.get("INTERNAL_AI_GATEWAY_HOST") or "internal-ai-gateway").strip()
    port = (os.environ.get("INTERNAL_AI_GATEWAY_PORT") or "8317").strip()
    proc = subprocess.run(
        ["tailscale", "ip", "-4", hostname],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(
            f"Could not resolve Tailscale IPv4 for {hostname}: {proc.stderr.strip() or 'no output'}"
        )
    ip = proc.stdout.strip().splitlines()[0].strip()
    return f"http://{ip}:{port}"


def select_incremental_bases(
    *,
    commits_newest_first: list[str],
    head_sha: str,
    app_login: str,
    reviews: list[dict[str, Any]],
    inline_comments: list[dict[str, Any]],
) -> dict[str, str]:
    """Choose per-reviewer incremental base commits when safe, or '' for a full PR diff.

    A reviewer uses an incremental diff (`last_pass..head`) ONLY when it already has a
    completed passing review on an earlier commit in the PR and zero unaddressed P0/P1
    findings. If it has an outstanding P0/P1 finding (including legacy Codex blockers),
    it returns '' so it re-reviews the full PR diff and verifies the fix cannot be
    bypassed by an unrelated commit.
    """
    state = evaluate_pr_state(
        commits_newest_first=commits_newest_first,
        head_sha=head_sha,
        app_login=app_login,
        app_slug=app_login.removesuffix("[bot]"),
        reviews=reviews,
        inline_comments=inline_comments,
        threads={"totalCount": 0, "nodes": []},
        job_results={},
    )
    bases: dict[str, str] = {}
    for r in REVIEWERS:
        pas = state["passing_commit"][r]
        if pas and pas != head_sha and state["fix_reviewed"][r]:
            bases[r] = pas
        else:
            bases[r] = ""
    return bases


def cmd_prepare(_args: argparse.Namespace) -> int:
    repo = os.environ["REPO"]
    pr = os.environ["PR"]
    event = os.environ.get("EVENT", "")
    commenter = os.environ.get("COMMENTER", "")
    commenter_type = os.environ.get("COMMENTER_TYPE", "")
    comment_id = os.environ.get("COMMENT_ID", "")
    comment_body = os.environ.get("COMMENT_BODY", "")
    mode = os.environ.get("MODE", "review") or "review"
    force = os.environ.get("FORCE", "false").lower() == "true"
    app_slug = os.environ["APP_SLUG"]
    app_login = f"{app_slug}[bot]"
    token = os.environ["GH_TOKEN"]
    status_token = os.environ["STATUS_TOKEN"]
    run_url = os.environ["RUN_URL"]

    skip_outputs = {
        "pr": pr,
        "run_gate": "false",
        "run_claude": "false",
        "run_codex": "false",
        "claude_review_base": "",
        "codex_review_base": "",
        "requested": "false",
        "head_sha": "",
        "base_sha": "",
        "base_ref": "",
        "pr_title": "",
    }

    requested = False
    if event == "issue_comment":
        if commenter_type != "User" or not commenter:
            write_github_outputs(skip_outputs)
            return 0
        perm = gh_api(f"repos/{repo}/collaborators/{commenter}/permission", token=token)
        role = (perm or {}).get("role_name", "")
        if role not in ("admin", "maintain", "write"):
            print(f"Ignoring review request from {commenter} ({role})")
            write_github_outputs(skip_outputs)
            return 0
        requested = True
        if re.search(r"(?:^|\s)(?:--force|force)(?:\s|$)", comment_body, re.IGNORECASE):
            force = True
        if comment_id:
            gh_api(
                f"repos/{repo}/issues/comments/{comment_id}/reactions",
                token=token,
                method="POST",
                fields={"content": "eyes"},
            )

    pr_data = gh_api(f"repos/{repo}/pulls/{pr}", token=token)
    if pr_data.get("state") != "open" or (pr_data.get("base") or {}).get("ref") != "main":
        write_github_outputs(skip_outputs)
        return 0
    if (pr_data.get("user") or {}).get("login") == app_login:
        print(f"PR #{pr} is authored by {app_login}; skipping.")
        write_github_outputs(skip_outputs)
        return 0

    head_sha = pr_data["head"]["sha"]
    base_sha = pr_data["base"]["sha"]
    base_ref = pr_data["base"]["ref"]
    pr_title = pr_data.get("title") or f"PR #{pr}"
    is_draft = bool(pr_data.get("draft"))
    head_repo = (pr_data.get("head") or {}).get("repo") or {}
    is_fork = head_repo.get("full_name") != repo

    if event in ("pull_request_target", "workflow_run"):
        if is_draft:
            print(f"PR #{pr} is a draft; skipping automatic AI review.")
            write_github_outputs(skip_outputs)
            return 0
        if is_fork:
            print(f"PR #{pr} is from a fork; waiting for maintainer @gradiated-review trigger.")
            set_commit_status(
                repo=repo,
                sha=head_sha,
                state="pending",
                description="Fork PR: maintainer comment @gradiated-review to run AI reviews",
                run_url=run_url,
                token=status_token,
            )
            write_github_outputs(skip_outputs)
            return 0

    review_bases = {"claude": "", "codex": ""}
    if mode == "gate-only":
        run_claude = False
        run_codex = False
    elif force:
        run_claude = True
        run_codex = True
    else:
        reviews_raw = gh_api(f"repos/{repo}/pulls/{pr}/reviews", token=token, paginate=True) or []
        reviewed_head: set[str] = set()
        reviews_norm = []
        for rev in reviews_raw:
            login = (rev.get("user") or {}).get("login")
            body = rev.get("body") or ""
            reviews_norm.append(
                {
                    "id": rev.get("id"),
                    "login": login,
                    "state": rev.get("state"),
                    "commit_id": rev.get("commit_id"),
                    "body": body,
                }
            )
            if login != app_login:
                continue
            marker = parse_review_marker(body)
            if marker and marker.get("status") == "completed" and marker.get("commit") == head_sha:
                reviewed_head.add(marker["reviewer"])
        run_claude = "claude" not in reviewed_head
        run_codex = "codex" not in reviewed_head

        if run_claude or run_codex:
            commits_raw = gh_api(f"repos/{repo}/pulls/{pr}/commits", token=token, paginate=True) or []
            commits_newest_first = [c["sha"] for c in reversed(commits_raw)]
            comments_raw = gh_api(f"repos/{repo}/pulls/{pr}/comments", token=token, paginate=True) or []
            inline_comments = [
                {
                    "review": c.get("pull_request_review_id"),
                    "login": (c.get("user") or {}).get("login"),
                    "reply": c.get("in_reply_to_id"),
                    "commit": c.get("original_commit_id"),
                    "body": c.get("body") or "",
                }
                for c in comments_raw
            ]
            review_bases = select_incremental_bases(
                commits_newest_first=commits_newest_first,
                head_sha=head_sha,
                app_login=app_login,
                reviews=reviews_norm,
                inline_comments=inline_comments,
            )

    if run_claude or run_codex:
        active = [REVIEWER_LABELS[r] for r, enabled in (("claude", run_claude), ("codex", run_codex)) if enabled]
        set_commit_status(
            repo=repo,
            sha=head_sha,
            state="pending",
            description=f"Running AI reviews ({', '.join(active)}) on {head_sha[:7]}",
            run_url=run_url,
            token=status_token,
        )

    write_github_outputs(
        {
            "pr": pr,
            "run_gate": "true",
            "run_claude": "true" if run_claude else "false",
            "run_codex": "true" if run_codex else "false",
            "claude_review_base": review_bases["claude"] if run_claude else "",
            "codex_review_base": review_bases["codex"] if run_codex else "",
            "requested": "true" if requested else "false",
            "head_sha": head_sha,
            "base_sha": base_sha,
            "base_ref": base_ref,
            "pr_title": pr_title,
        }
    )
    return 0


def _run_claude(
    *,
    checkout: Path,
    diff_range: str,
    gateway_url: str,
    api_key: str,
    model: str,
    effort: str,
    timeout_s: int,
) -> dict[str, Any]:
    allowed_tools = ",".join(
        [
            "Read",
            "Glob",
            "Grep",
            "Bash(git diff*)",
            "Bash(git log*)",
            "Bash(git show*)",
            "Bash(git status*)",
            "Bash(git ls-files*)",
            "Bash(git rev-parse*)",
            "Bash(git merge-base*)",
            "Skill",
        ]
    )
    cmd = [
        "claude",
        "--bare",
        "-p",
        f"/code-review {diff_range}",
        "--model",
        model,
        "--effort",
        effort,
        "--output-format",
        "json",
        "--no-session-persistence",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "Read,Glob,Grep,Bash,Skill",
        "--allowedTools",
        allowed_tools,
        "--max-turns",
        "30",
    ]
    # Minimal isolated environment: no GitHub tokens or app private keys.
    with tempfile.TemporaryDirectory(prefix="claude-home-") as tmp_home:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": tmp_home,
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "ANTHROPIC_BASE_URL": gateway_url,
            "ANTHROPIC_API_KEY": api_key,
        }
        proc = subprocess.run(cmd, cwd=str(checkout), env=env, capture_output=True, text=True, timeout=timeout_s)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"claude exited with code {proc.returncode}: {detail}")
    return parse_claude_output(proc.stdout, repo_root=str(checkout))


def _run_codex(
    *,
    checkout: Path,
    base_sha: str,
    pr_title: str,
    gateway_url: str,
    api_key: str,
    model: str,
    effort: str,
    timeout_s: int,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="codex-work-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        out_file = tmp_path / "review.txt"
        codex_home = tmp_path / "codex-home"
        codex_home.mkdir()
        cmd = [
            "codex",
            "exec",
            "review",
            "--ignore-user-config",
            "--ignore-rules",
            "--ephemeral",
            "-m",
            model,
            "-c",
            'approval_policy="never"',
            "-c",
            'sandbox_mode="read-only"',
            "-c",
            f'model_reasoning_effort="{effort}"',
            "-c",
            'model_provider="proxy"',
            "-c",
            'model_providers.proxy.name="Internal AI Gateway"',
            "-c",
            f'model_providers.proxy.base_url="{gateway_url}/v1"',
            "-c",
            'model_providers.proxy.env_key="OPENAI_API_KEY"',
            "-c",
            'model_providers.proxy.wire_api="responses"',
            "--base",
            base_sha,
            f"--title={pr_title}",
            "-o",
            str(out_file),
        ]
        # Minimal isolated environment: no GitHub tokens or app private keys.
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": tmp_dir,
            "CODEX_HOME": str(codex_home),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "OPENAI_API_KEY": api_key,
        }
        proc = subprocess.run(cmd, cwd=str(checkout), env=env, capture_output=True, text=True, timeout=timeout_s)
        raw_out = out_file.read_text(encoding="utf-8") if out_file.exists() else ""
    if proc.returncode != 0:
        detail = (proc.stderr or raw_out or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"codex exited with code {proc.returncode}: {detail}")
    return parse_codex_output(raw_out, repo_root=str(checkout))


def cmd_run_reviewer(args: argparse.Namespace) -> int:
    reviewer = args.reviewer
    checkout = Path(args.checkout).resolve()
    base_sha = args.base_sha
    head_sha = args.head_sha
    requested_review_base = (args.review_base or "").strip()
    pr_title = args.title or ""
    output_path = Path(args.output)
    diff_lines_path = Path(args.diff_lines)
    timeout_s = int(os.environ.get("AI_REVIEW_TIMEOUT_SECONDS") or "720")

    if reviewer == "claude":
        model = (os.environ.get("AI_REVIEW_CLAUDE_MODEL") or "claude-opus-5-5").strip()
        effort = (os.environ.get("AI_REVIEW_CLAUDE_EFFORT") or "high").strip()
    else:
        model = (os.environ.get("AI_REVIEW_CODEX_MODEL") or "gpt-6.2-sol").strip()
        effort = (os.environ.get("AI_REVIEW_CODEX_EFFORT") or "high").strip()

    # Disable git fsmonitor / external diff helpers defensively on checked-out PR repo.
    subprocess.run(["git", "-C", str(checkout), "config", "--local", "core.fsmonitor", "false"], check=False)
    subprocess.run(["git", "-C", str(checkout), "config", "--local", "--unset-all", "diff.external"], check=False)

    # Always compute GitHub inline diff hunks from the full PR diff (base_sha...head_sha).
    pr_diff_proc = subprocess.run(
        ["git", "-C", str(checkout), "diff", "--no-ext-diff", "--unified=3", f"{base_sha}...{head_sha}"],
        capture_output=True,
        text=True,
        check=True,
    )
    diff_hunks = parse_diff_right_lines(pr_diff_proc.stdout)
    diff_lines_path.write_text(json.dumps(diff_hunks), encoding="utf-8")

    # Use incremental range (review_base..head_sha) only when review_base is a verified ancestor of head_sha.
    incremental = False
    effective_base = base_sha
    claude_range = f"{base_sha}...{head_sha}"
    if (
        re.fullmatch(r"[0-9a-f]{40}", requested_review_base)
        and requested_review_base != head_sha
        and subprocess.run(
            ["git", "-C", str(checkout), "merge-base", "--is-ancestor", requested_review_base, head_sha],
            check=False,
        ).returncode
        == 0
    ):
        incremental = True
        effective_base = requested_review_base
        claude_range = f"{requested_review_base}..{head_sha}"

    review_diff_proc = (
        subprocess.run(
            ["git", "-C", str(checkout), "diff", "--no-ext-diff", "--unified=3", claude_range],
            capture_output=True,
            text=True,
            check=True,
        )
        if incremental
        else pr_diff_proc
    )

    result_payload: dict[str, Any] = {
        "reviewer": reviewer,
        "model": model,
        "commit": head_sha,
        "review_base": effective_base,
        "incremental": incremental,
        "status": "failed",
        "summary": "",
        "error": None,
        "findings": [],
    }

    if not review_diff_proc.stdout.strip():
        summary = (
            f"No file changes since last reviewed commit `{effective_base[:7]}`."
            if incremental
            else "No file diff between base and head."
        )
        result_payload.update({"status": "completed", "summary": summary, "findings": []})
        output_path.write_text(json.dumps(result_payload, indent=2), encoding="utf-8")
        return 0

    try:
        api_key = os.environ["INTERNAL_AI_GATEWAY_API_KEY"].strip()
        if not api_key:
            raise RuntimeError("INTERNAL_AI_GATEWAY_API_KEY is empty.")
        gateway_url = resolve_gateway_base_url()

        last_err: Exception | None = None
        for attempt in range(2):
            start = time.monotonic()
            try:
                if reviewer == "claude":
                    parsed = _run_claude(
                        checkout=checkout,
                        diff_range=claude_range,
                        gateway_url=gateway_url,
                        api_key=api_key,
                        model=model,
                        effort=effort,
                        timeout_s=timeout_s,
                    )
                else:
                    parsed = _run_codex(
                        checkout=checkout,
                        base_sha=effective_base,
                        pr_title=pr_title,
                        gateway_url=gateway_url,
                        api_key=api_key,
                        model=model,
                        effort=effort,
                        timeout_s=timeout_s,
                    )
                result_payload.update(
                    {
                        "status": "completed",
                        "summary": parsed["summary"],
                        "findings": parsed["findings"],
                    }
                )
                last_err = None
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                elapsed = time.monotonic() - start
                if attempt == 0 and elapsed < 45 and not isinstance(exc, subprocess.TimeoutExpired):
                    print(f"{reviewer} attempt 1 failed quickly ({exc}); retrying in 5s...", file=sys.stderr)
                    time.sleep(5)
                    continue
                break

        if last_err is not None:
            raise last_err
    except Exception as exc:  # noqa: BLE001
        result_payload["status"] = "failed"
        result_payload["error"] = str(exc)
        print(f"{reviewer} review failed: {exc}", file=sys.stderr)
        output_path.write_text(json.dumps(result_payload, indent=2), encoding="utf-8")
        return 1

    output_path.write_text(json.dumps(result_payload, indent=2), encoding="utf-8")
    blocking = sum(1 for f in result_payload["findings"] if f["severity"] in BLOCKING_SEVERITIES)
    print(
        f"{REVIEWER_LABELS[reviewer]} review completed on {head_sha[:7]}: "
        f"{len(result_payload['findings'])} finding(s), {blocking} blocking."
    )
    return 0


def build_review_submission(
    result: dict[str, Any],
    diff_hunks: dict[str, list[list[int]]],
    run_url: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build (primary_payload, fallback_body_only_payload) for GitHub's create-review API."""
    reviewer = result["reviewer"]
    label = REVIEWER_LABELS[reviewer]
    model = result["model"]
    commit = result["commit"]
    status = result["status"]
    findings: list[dict[str, Any]] = result.get("findings") or []
    blocking_count = sum(1 for f in findings if f["severity"] in BLOCKING_SEVERITIES)
    marker = make_review_marker(
        reviewer=reviewer,
        commit=commit,
        model=model,
        status=status,
        blocking_count=blocking_count,
        finding_count=len(findings),
    )

    if status != "completed":
        err = (result.get("error") or "Unknown error").strip()
        body = "\n\n".join(
            [
                f"**{label} Review (`{model}`) failed on `{commit[:7]}`.**",
                f"```\n{err[:1500]}\n```",
                f"Comment `@gradiated-review` to retry. Run: {run_url}",
                marker,
            ]
        )
        payload = {"commit_id": commit, "event": "COMMENT", "body": body}
        return payload, payload

    inline_comments: list[dict[str, Any]] = []
    body_findings: list[dict[str, Any]] = []
    for finding in findings:
        placement = place_finding_inline(finding, diff_hunks)
        if placement is not None:
            inline_comments.append({**placement, "body": format_finding_markdown(reviewer, finding)})
        else:
            body_findings.append(finding)

    def compose_body(extra_findings: list[dict[str, Any]]) -> str:
        non_blocking = len(findings) - blocking_count
        review_base = str(result.get("review_base") or "")
        scope = (
            f"incremental `{review_base[:7]}..{commit[:7]}`"
            if result.get("incremental") and review_base
            else f"`{commit[:7]}`"
        )
        if not findings:
            header = f"**{label} Review (`{model}`):** No issues found on {scope}."
        else:
            header = (
                f"**{label} Review (`{model}`):** Found {len(findings)} issue(s) on {scope} "
                f"({blocking_count} blocking P0/P1, {non_blocking} non-blocking P2/P3)."
            )
        sections = [header]
        summary = (result.get("summary") or "").strip()
        if summary:
            sections.append(summary)
        if extra_findings:
            heading = (
                "### Findings (outside diff hunks)"
                if len(extra_findings) < len(findings)
                else "### Findings"
            )
            rendered = [
                format_finding_markdown(reviewer, f, include_location=True) for f in extra_findings
            ]
            sections.append(heading + "\n\n" + "\n\n---\n\n".join(rendered))
        sections.append(f"Run: {run_url}")
        sections.append(marker)
        return "\n\n".join(sections)

    primary: dict[str, Any] = {
        "commit_id": commit,
        "event": "COMMENT",
        "body": compose_body(body_findings),
    }
    if inline_comments:
        primary["comments"] = inline_comments

    fallback: dict[str, Any] = {
        "commit_id": commit,
        "event": "COMMENT",
        "body": compose_body(findings),
    }
    return primary, fallback


def cmd_post_review(args: argparse.Namespace) -> int:
    repo = os.environ["REPO"]
    pr = os.environ["PR"]
    token = os.environ["GH_TOKEN"]
    run_url = os.environ["RUN_URL"]

    result_path = Path(args.result)
    diff_path = Path(args.diff_lines)
    if not result_path.exists():
        # Reviewer step was cancelled or crashed before writing result.
        result = {
            "reviewer": args.reviewer,
            "model": args.model or "unknown",
            "commit": args.head_sha,
            "status": "failed",
            "summary": "",
            "error": "Reviewer process did not produce an output file (timed out or crashed).",
            "findings": [],
        }
    else:
        result = json.loads(result_path.read_text(encoding="utf-8"))

    diff_hunks = json.loads(diff_path.read_text(encoding="utf-8")) if diff_path.exists() else {}
    primary, fallback = build_review_submission(result, diff_hunks, run_url)

    try:
        gh_api(f"repos/{repo}/pulls/{pr}/reviews", token=token, method="POST", json_body=primary)
    except RuntimeError as exc:
        if "422" in str(exc) and primary.get("comments"):
            print(f"GitHub rejected inline comment placement (422); retrying with body-only findings: {exc}", file=sys.stderr)
            gh_api(f"repos/{repo}/pulls/{pr}/reviews", token=token, method="POST", json_body=fallback)
        else:
            raise
    return 0


def evaluate_pr_state(
    *,
    commits_newest_first: list[str],
    head_sha: str,
    app_login: str,
    app_slug: str,
    reviews: list[dict[str, Any]],
    inline_comments: list[dict[str, Any]],
    threads: dict[str, Any],
    job_results: dict[str, str],
) -> dict[str, Any]:
    """Pure gate evaluation over GitHub API data for both Claude and Codex."""
    commit_index = {sha: i + 1 for i, sha in enumerate(commits_newest_first)}
    missing_idx = 100000

    def idx(sha: str) -> int:
        return commit_index.get(sha, missing_idx)

    # Map review_id -> count of blocking inline comments authored by the app,
    # and carry forward any legacy chatgpt-codex-connector[bot] P0/P1 blockers during cutover.
    inline_blocking_by_review: dict[Any, int] = {}
    legacy_codex_blocking_commits: list[str] = []
    for c in inline_comments:
        if c.get("reply") is not None or not BLOCKING_BADGE_RE.search(c.get("body") or ""):
            continue
        if c.get("login") == app_login:
            rid = c.get("review")
            inline_blocking_by_review[rid] = inline_blocking_by_review.get(rid, 0) + 1
        elif c.get("login") == LEGACY_CODEX_BOT and c.get("commit"):
            legacy_codex_blocking_commits.append(str(c["commit"]))

    passing_commit: dict[str, str | None] = {r: None for r in REVIEWERS}
    passing_model: dict[str, str] = {r: "" for r in REVIEWERS}
    blocking_commit: dict[str, str | None] = {r: None for r in REVIEWERS}
    latest_head_status: dict[str, str | None] = {r: None for r in REVIEWERS}

    for sha in legacy_codex_blocking_commits:
        prev_blk = blocking_commit["codex"]
        if prev_blk is None or idx(sha) < idx(prev_blk):
            blocking_commit["codex"] = sha

    for rev in reviews:
        if rev.get("login") != app_login:
            continue
        marker = parse_review_marker(rev.get("body") or "")
        if not marker:
            continue
        reviewer = marker["reviewer"]
        commit = marker["commit"]
        status = marker.get("status")
        marker_blocking = int(marker.get("blocking_count") or 0)
        inline_blocking = inline_blocking_by_review.get(rev.get("id"), 0)
        effective_blocking = max(marker_blocking, inline_blocking)

        if commit == head_sha:
            latest_head_status[reviewer] = status

        if status == "completed" and effective_blocking == 0 and commit in commit_index:
            prev = passing_commit[reviewer]
            if prev is None or idx(commit) < idx(prev):
                passing_commit[reviewer] = commit
                passing_model[reviewer] = str(marker.get("model") or "")
        elif effective_blocking > 0:
            prev_blk = blocking_commit[reviewer]
            if prev_blk is None or idx(commit) < idx(prev_blk):
                blocking_commit[reviewer] = commit

    fix_reviewed: dict[str, bool] = {}
    failed_on_head: dict[str, bool] = {}
    for r in REVIEWERS:
        blk = blocking_commit[r]
        pas = passing_commit[r]
        if blk is None:
            fix_reviewed[r] = True
        else:
            fix_reviewed[r] = pas is not None and idx(pas) < idx(blk)

        jr = (job_results.get(r) or "").lower()
        job_failed = jr in ("failure", "cancelled", "timed_out")
        marker_failed = latest_head_status[r] == "failed" and pas != head_sha
        failed_on_head[r] = job_failed or marker_failed

    items: list[str] = []
    for node in threads.get("nodes") or []:
        if node.get("isResolved"):
            continue
        comments_nodes = ((node.get("comments") or {}).get("nodes")) or []
        if not comments_nodes:
            continue
        first = comments_nodes[0]
        author_login = (first.get("author") or {}).get("login") or "ghost"
        body = first.get("body") or ""
        url = first.get("url") or ""
        path = node.get("path") or ""
        if author_login in (app_slug, app_login, "chatgpt-codex-connector") and BLOCKING_BADGE_RE.search(body):
            sev = BADGE_SEVERITY_RE.search(body)
            sev_label = sev.group(1) if sev else "P1"
            title_m = BADGE_TITLE_RE.search(body)
            raw_title = title_m.group(1).strip() if title_m else "finding"
            title = re.sub(r"<!--.*?-->", "", " ".join(raw_title.split())).strip() or "finding"
            who = "Claude" if "[Claude]" in body else ("Codex" if "[Codex]" in body or author_login == "chatgpt-codex-connector" else "AI")
            items.append(f"- Open {who} {sev_label}: [{title}]({url})")
        else:
            items.append(f"- Unresolved thread by @{author_login} on `{path}`: {url}")

    total_threads = int(threads.get("totalCount") or 0)
    if total_threads > 100:
        items.append(f"- {total_threads} review threads: too many to check automatically.")

    for r in REVIEWERS:
        label = REVIEWER_LABELS[r]
        if failed_on_head[r]:
            items.append(
                f"- {label} review failed on `{head_sha[:7]}`. Comment `@gradiated-review` to retry."
            )
        elif not passing_commit[r]:
            if blocking_commit[r] is None:
                items.append(f"- Waiting for a passing {label} review.")

        if not fix_reviewed[r] and blocking_commit[r] is not None:
            blk = blocking_commit[r]
            if idx(head_sha) < idx(blk):
                items.append(
                    f"- Waiting for a clean {label} review of the latest fix: {label} raised a P0/P1 finding on `{blk[:7]}` and has not yet reviewed a newer commit without one."
                )
            else:
                items.append(
                    f"- Waiting for a fix: {label} raised a P0/P1 finding on `{blk[:7]}`, the latest commit. Push a fix for re-review."
                )

    both_passed = all(
        passing_commit[r] is not None and fix_reviewed[r] and not failed_on_head[r]
        for r in REVIEWERS
    )
    if both_passed:
        status_state = "success"
        status_desc = (
            f"Claude ({passing_commit['claude'][:7]}) & Codex ({passing_commit['codex'][:7]}) passed"
        )
    elif any(failed_on_head[r] for r in REVIEWERS):
        failed_names = ", ".join(REVIEWER_LABELS[r] for r in REVIEWERS if failed_on_head[r])
        status_state = "failure"
        status_desc = f"AI review failed ({failed_names}) on {head_sha[:7]}: comment @gradiated-review to retry"
    elif any(not fix_reviewed[r] for r in REVIEWERS):
        blocked_names = ", ".join(REVIEWER_LABELS[r] for r in REVIEWERS if not fix_reviewed[r])
        status_state = "failure"
        status_desc = f"Blocking P0/P1 findings from {blocked_names}"
    else:
        missing_names = ", ".join(REVIEWER_LABELS[r] for r in REVIEWERS if not passing_commit[r])
        status_state = "pending"
        status_desc = f"Waiting for AI reviews: {missing_names}"

    # Active approval and latest gate review body (ignoring reviewer-only comment reviews).
    approval_id = None
    for rev in reviews:
        if rev.get("login") == app_login and rev.get("state") not in ("COMMENTED", "PENDING"):
            approval_id = rev.get("id") if rev.get("state") == "APPROVED" else None

    last_gate_body = ""
    for rev in reviews:
        if rev.get("login") == app_login and GATE_STATE_PREFIX in (rev.get("body") or ""):
            last_gate_body = rev.get("body") or ""

    return {
        "passing_commit": passing_commit,
        "passing_model": passing_model,
        "blocking_commit": blocking_commit,
        "fix_reviewed": fix_reviewed,
        "failed_on_head": failed_on_head,
        "both_passed": both_passed,
        "items": items,
        "total_threads": total_threads,
        "status_state": status_state,
        "status_description": status_desc[:140],
        "approval_id": approval_id,
        "last_gate_body": last_gate_body,
    }


def cmd_evaluate_gate(_args: argparse.Namespace) -> int:
    repo = os.environ["REPO"]
    pr = os.environ["PR"]
    token = os.environ["GH_TOKEN"]
    status_token = os.environ["STATUS_TOKEN"]
    app_slug = os.environ["APP_SLUG"]
    app_login = f"{app_slug}[bot]"
    requested = os.environ.get("REQUESTED", "").lower() == "true"
    run_url = os.environ["RUN_URL"]
    job_results = {
        "claude": os.environ.get("CLAUDE_JOB_RESULT", ""),
        "codex": os.environ.get("CODEX_JOB_RESULT", ""),
    }

    pr_data = gh_api(f"repos/{repo}/pulls/{pr}", token=token)
    if pr_data.get("state") != "open" or (pr_data.get("base") or {}).get("ref") != "main":
        return 0
    if (pr_data.get("user") or {}).get("login") == app_login:
        print(f"PR #{pr} is authored by {app_login}; not reviewing.")
        return 0

    head_sha = pr_data["head"]["sha"]
    commits_raw = gh_api(f"repos/{repo}/pulls/{pr}/commits", token=token, paginate=True) or []
    commits_newest_first = [c["sha"] for c in reversed(commits_raw)]

    reviews_raw = gh_api(f"repos/{repo}/pulls/{pr}/reviews", token=token, paginate=True) or []
    reviews = [
        {
            "id": r.get("id"),
            "login": (r.get("user") or {}).get("login"),
            "state": r.get("state"),
            "commit_id": r.get("commit_id"),
            "body": r.get("body") or "",
        }
        for r in reviews_raw
    ]

    comments_raw = gh_api(f"repos/{repo}/pulls/{pr}/comments", token=token, paginate=True) or []
    inline_comments = [
        {
            "review": c.get("pull_request_review_id"),
            "login": (c.get("user") or {}).get("login"),
            "reply": c.get("in_reply_to_id"),
            "commit": c.get("original_commit_id"),
            "body": c.get("body") or "",
        }
        for c in comments_raw
    ]

    owner, name = repo.split("/", 1)
    graphql_resp = gh_api(
        "graphql",
        token=token,
        graphql_vars={
            "owner": owner,
            "name": name,
            "pr": int(pr),
            "query": """
                query($owner: String!, $name: String!, $pr: Int!) {
                  repository(owner: $owner, name: $name) {
                    pullRequest(number: $pr) {
                      reviewThreads(first: 100) {
                        totalCount
                        nodes { isResolved path comments(first: 1) { nodes { author { login } body url } } }
                      }
                    }
                  }
                }
            """,
        },
    )
    threads = graphql_resp["data"]["repository"]["pullRequest"]["reviewThreads"]

    state = evaluate_pr_state(
        commits_newest_first=commits_newest_first,
        head_sha=head_sha,
        app_login=app_login,
        app_slug=app_slug,
        reviews=reviews,
        inline_comments=inline_comments,
        threads=threads,
        job_results=job_results,
    )

    print(f"PR #{pr} {head_sha}: {state['status_state']} - {state['status_description']}")
    set_commit_status(
        repo=repo,
        sha=head_sha,
        state=state["status_state"],
        description=state["status_description"],
        run_url=run_url,
        token=status_token,
    )

    items = state["items"]
    approval_id = state["approval_id"]
    if items:
        joined = "\n".join(items)
        print(f"PR #{pr}: not approving:\n{joined}")
        digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
        marker = f"{GATE_STATE_PREFIX}{digest} -->"
        if approval_id is not None:
            gh_api(
                f"repos/{repo}/pulls/{pr}/reviews/{approval_id}/dismissals",
                token=token,
                method="PUT",
                fields={
                    "event": "DISMISS",
                    "message": "New outstanding review items; see the next gradiated-review comment.",
                },
            )
        elif not requested and marker in state["last_gate_body"]:
            print(f"PR #{pr}: same outstanding items as the last gate comment; skipping repost.")
            return 0

        body = "\n".join(
            [
                "**Not approved yet.** Outstanding:",
                "",
                joined,
                "",
                "I re-run reviews on pushes and re-check every 15 minutes once threads are resolved. Comment `@gradiated-review` to re-check now (or `/review --force` to re-run both reviewers).",
                "",
                f"Rule: `.github/workflows/ai-review-gate.yml`. Run: {run_url}",
                marker,
            ]
        )
        gh_api(
            f"repos/{repo}/pulls/{pr}/reviews",
            token=token,
            method="POST",
            fields={"event": "COMMENT", "commit_id": head_sha, "body": body},
        )
        return 0

    if approval_id is not None:
        print(f"PR #{pr}: {app_login} already approved.")
        return 0

    based: list[str] = []
    for r in REVIEWERS:
        label = REVIEWER_LABELS[r]
        sha = state["passing_commit"][r]
        model = state["passing_model"][r]
        model_suffix = f" (`{model}`)" if model else ""
        based.append(f"- {label}{model_suffix} reviewed `{sha}` with no blocking (P0/P1) findings.")
        if state["blocking_commit"][r]:
            based.append(
                f"- Earlier {label} P0/P1 findings on `{state['blocking_commit'][r]}` were followed by a clean {label} review."
            )
    body = "\n".join(
        [
            "**Approved.** Both AI reviews passed:",
            "",
            *based,
            f"- No unresolved review threads ({state['total_threads']} in total).",
            "",
            f"Rule: `.github/workflows/ai-review-gate.yml`. Run: {run_url}",
        ]
    )
    print(f"PR #{pr} {head_sha}: approving")
    gh_api(
        f"repos/{repo}/pulls/{pr}/reviews",
        token=token,
        method="POST",
        fields={"event": "APPROVE", "commit_id": head_sha, "body": body},
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gradiated Claude + Codex PR review gate runner")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("prepare")

    run_p = sub.add_parser("run-reviewer")
    run_p.add_argument("--reviewer", choices=REVIEWERS, required=True)
    run_p.add_argument("--checkout", required=True)
    run_p.add_argument("--base-sha", required=True)
    run_p.add_argument("--head-sha", required=True)
    run_p.add_argument("--review-base", default="")
    run_p.add_argument("--title", default="")
    run_p.add_argument("--output", required=True)
    run_p.add_argument("--diff-lines", required=True)

    post_p = sub.add_parser("post-review")
    post_p.add_argument("--reviewer", choices=REVIEWERS, required=True)
    post_p.add_argument("--head-sha", required=True)
    post_p.add_argument("--model", default="")
    post_p.add_argument("--result", required=True)
    post_p.add_argument("--diff-lines", required=True)

    sub.add_parser("evaluate-gate")

    parsed = parser.parse_args(argv)
    if parsed.command == "prepare":
        return cmd_prepare(parsed)
    if parsed.command == "run-reviewer":
        return cmd_run_reviewer(parsed)
    if parsed.command == "post-review":
        return cmd_post_review(parsed)
    if parsed.command == "evaluate-gate":
        return cmd_evaluate_gate(parsed)
    raise AssertionError(f"Unhandled command: {parsed.command}")


if __name__ == "__main__":
    raise SystemExit(main())
