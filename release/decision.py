"""Decide whether a push to main may publish automatically or needs a person.

Rules (code always wins over AI):
  * No trustworthy baseline (last successfully published commit) -> review.
  * Any changed path outside the UI allow-list -> review.
    Renames and copies count on both sides; deletions count too.
  * Only a UI-only change may be decided by the AI reviewer, and only a
    valid {"decision": "auto"|"review", "reason": "..."} answer can say auto.
  * Missing, invalid or failed AI answers -> review.

Run in GitHub Actions:
  python -m release.decision scope   # baseline, paths, AI eligibility, ui.diff
  python -m release.ai_review ...    # optional model step (UI-only changes)
  python -m release.decision final   # final decision, job outputs, summary
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

AI_ELIGIBLE = frozenset({"frontend/index.html", "frontend/style.css", "frontend/app.js"})
PUBLISH_JOB = "Publish catalog"
WORKFLOW_FILE = "release.yml"
DECISIONS = ("auto", "review")


# ---------------------------------------------------------------- git

def git(*args, cwd=None):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def is_ancestor(base, head, cwd=None):
    result = subprocess.run(["git", "merge-base", "--is-ancestor", base, head],
                            cwd=cwd, capture_output=True)
    return result.returncode == 0


def changed_paths(base, head, cwd=None):
    """Every path touched between base and head, both sides of renames/copies."""
    out = git("diff", "--name-status", "-z", "-M", "-C", "--no-ext-diff", base, head, cwd=cwd)
    fields = out.split("\0")
    paths = set()
    i = 0
    while i < len(fields) and fields[i]:
        status = fields[i]
        if status[0] in "RC":
            paths.update(fields[i + 1:i + 3])
            i += 3
        else:
            paths.add(fields[i + 1])
            i += 2
    return sorted(paths)


# ---------------------------------------------------------------- baseline

def github_get(path, token):
    request = urllib.request.Request(
        "https://api.github.com" + path,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def find_baseline(runs, jobs_for_run, current_run_id=None):
    """Return head_sha of the newest main push whose publish job succeeded.

    runs: workflow runs, newest first (GitHub API objects).
    jobs_for_run: callable(run_id) -> list of job objects.
    """
    for run in runs:
        if str(run.get("id")) == str(current_run_id):
            continue
        if run.get("event") != "push" or run.get("head_branch") != "main":
            continue
        if run.get("status") != "completed":
            continue
        for job in jobs_for_run(run["id"]):
            if job.get("name") == PUBLISH_JOB and job.get("conclusion") == "success":
                return run["head_sha"]
    return None


def baseline_from_github(repo, token, current_run_id):
    runs = github_get(f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs"
                      "?branch=main&event=push&status=completed&per_page=100", token)
    def jobs(run_id):
        return github_get(f"/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100",
                          token).get("jobs", [])
    return find_baseline(runs.get("workflow_runs", []), jobs, current_run_id)


# ---------------------------------------------------------------- environments

REVIEW_ENVIRONMENT = "review-required"


def reviewer_rule(environment):
    """Return (ok, message) for the review-required environment's API object."""
    if not isinstance(environment, dict):
        return False, "Environment data is missing or unreadable."
    for rule in environment.get("protection_rules") or []:
        if rule.get("type") != "required_reviewers":
            continue
        names = []
        for entry in rule.get("reviewers") or []:
            who = entry.get("reviewer") or {}
            names.append(who.get("login") or who.get("slug") or who.get("name") or "?")
        if names:
            extra = " (prevent self-review on)" if rule.get("prevent_self_review") else ""
            return True, f"Required reviewers: {', '.join(names)}{extra}."
        return False, "Required reviewers rule exists but lists nobody."
    return False, f"Environment '{environment.get('name', '?')}' has no required reviewers rule."


def branch_note(environment):
    policy = (environment or {}).get("deployment_branch_policy")
    if not policy:
        return "Warning: any branch may deploy to this environment; restrict it to main."
    return "Deployment branches are restricted."


def run_check_reviewers():
    try:
        environment = github_get(f"/repos/{os.environ['GITHUB_REPOSITORY']}/environments/"
                                 f"{REVIEW_ENVIRONMENT}", os.environ["GITHUB_TOKEN"])
    except KeyError as error:
        ok, message, note = False, f"Missing environment variable {error}.", ""
    except (OSError, ValueError, urllib.error.URLError) as error:
        ok, message, note = False, f"Could not read environment '{REVIEW_ENVIRONMENT}': {error}", ""
    else:
        ok, message = reviewer_rule(environment)
        note = branch_note(environment)
    status = "verified" if ok else "NOT verified - run stopped"
    print(f"{REVIEW_ENVIRONMENT}: {status}. {message} {note}".strip())
    append("GITHUB_STEP_SUMMARY", f"### Reviewer rule\n\n`{REVIEW_ENVIRONMENT}`: **{status}**. "
           f"{message} {note}\n\n")
    if not ok:
        print(f"::error::{message}")
        return 1
    return 0


# ---------------------------------------------------------------- decision

def parse_ai_answer(raw):
    """Return (decision, reason) or None if the answer is not trustworthy."""
    try:
        answer = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(answer, dict):
        return None
    decision, reason = answer.get("decision"), answer.get("reason")
    if decision not in DECISIONS or not isinstance(reason, str) or not reason.strip():
        return None
    return decision, reason.strip()


def scope(baseline, paths):
    """Code-only rules. Returns (ai_eligible, reason)."""
    if not baseline:
        return False, "No trustworthy published baseline; a person must review."
    if not paths:
        return False, "No changed paths found since the published baseline; a person must confirm."
    blocked = [p for p in paths if p not in AI_ELIGIBLE]
    if blocked:
        return False, "Changes outside the UI allow-list need a person: " + ", ".join(blocked)
    return True, "Only UI files changed; AI review allowed."


def decide(baseline, paths, ai_raw=None):
    """Final decision dict: decision, decided_by, reason."""
    eligible, reason = scope(baseline, paths)
    if not eligible:
        return {"decision": "review", "decided_by": "code", "reason": reason}
    if ai_raw is None:
        return {"decision": "review", "decided_by": "code",
                "reason": "UI-only change, but no AI answer is available."}
    answer = parse_ai_answer(ai_raw)
    if answer is None:
        return {"decision": "review", "decided_by": "code",
                "reason": "UI-only change, but the AI answer was missing or invalid."}
    decision, ai_reason = answer
    return {"decision": decision, "decided_by": "ai", "reason": ai_reason}


# ---------------------------------------------------------------- reporting

def summary_markdown(baseline, candidate, paths, result):
    def cell(text):
        return str(text).replace("|", "\\|").replace("\n", " ")
    lines = [
        "## Release decision",
        "",
        "| | |",
        "|---|---|",
        f"| Published baseline | `{cell(baseline or 'none')}` |",
        f"| Candidate | `{cell(candidate)}` |",
        f"| Decision | **{result['decision']}** |",
        f"| Decided by | {result['decided_by']} |",
        f"| Reason | {cell(result['reason'])} |",
        "",
        "### Changed paths",
        "",
    ]
    lines += [f"- `{p}`{'' if p in AI_ELIGIBLE else ' (needs a person)'}" for p in paths] or ["- none"]
    return "\n".join(lines) + "\n"


def append(env_name, text):
    target = os.environ.get(env_name)
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)


def ui_diff(base, head, cwd=None):
    """Diff of the AI-eligible files only: the only thing the model ever sees."""
    return git("diff", "--no-ext-diff", "--no-color", base, head, "--", *sorted(AI_ELIGIBLE), cwd=cwd)


def run_scope(state_file, diff_file):
    candidate = os.environ.get("GITHUB_SHA") or git("rev-parse", "HEAD").strip()
    baseline, paths, note = None, [], ""
    try:
        found = baseline_from_github(os.environ["GITHUB_REPOSITORY"],
                                     os.environ["GITHUB_TOKEN"],
                                     os.environ.get("GITHUB_RUN_ID"))
        if found and is_ancestor(found, candidate):
            baseline = found
            paths = changed_paths(baseline, candidate)
        elif found:
            note = f"Last published commit {found} is not an ancestor of the candidate."
    except KeyError as error:
        note = f"Missing environment variable {error}."
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as error:
        note = f"Could not determine the published baseline: {error}"

    eligible, reason = scope(baseline, paths)
    if eligible:
        with open(diff_file, "w", encoding="utf-8") as handle:
            handle.write(ui_diff(baseline, candidate))
    state = {"baseline": baseline, "candidate": candidate, "paths": paths,
             "ai_eligible": eligible, "note": note}
    with open(state_file, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    print(json.dumps({**state, "scope_reason": reason}, indent=2))
    append("GITHUB_OUTPUT", f"ai_eligible={'true' if eligible else 'false'}\n")


def run_final(state_file, ai_file):
    try:
        with open(state_file, encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        state = {"baseline": None, "candidate": os.environ.get("GITHUB_SHA", "unknown"),
                 "paths": [], "note": "Scope step produced no state."}
    ai_raw = None
    if ai_file and os.path.exists(ai_file):
        with open(ai_file, encoding="utf-8") as handle:
            ai_raw = handle.read()

    baseline, candidate, paths = state.get("baseline"), state.get("candidate"), state.get("paths", [])
    result = decide(baseline, paths, ai_raw)
    if state.get("note") and not baseline:
        result["reason"] = f"{state['note']} {result['reason']}"

    print(json.dumps({"baseline": baseline, "candidate": candidate, "paths": paths, **result}, indent=2))
    append("GITHUB_OUTPUT", "".join(f"{k}={result[k]}\n" for k in ("decision", "decided_by"))
           + f"baseline={baseline or ''}\n")
    append("GITHUB_STEP_SUMMARY", summary_markdown(baseline, candidate, paths, result))


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="stage", required=True)
    sub.add_parser("check-reviewers", help="stop unless review-required has required reviewers")
    s = sub.add_parser("scope", help="find baseline, changed paths and AI eligibility")
    s.add_argument("--state", default="decision-state.json")
    s.add_argument("--diff", default="ui.diff")
    f = sub.add_parser("final", help="combine code rules with the AI answer")
    f.add_argument("--state", default="decision-state.json")
    f.add_argument("--ai-response", default="ai.json")
    args = parser.parse_args(argv)
    if args.stage == "check-reviewers":
        return run_check_reviewers()
    if args.stage == "scope":
        run_scope(args.state, args.diff)
    else:
        run_final(args.state, args.ai_response)
    return 0


if __name__ == "__main__":
    sys.exit(main())
