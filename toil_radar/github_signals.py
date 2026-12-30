"""Toil signals from GitHub Actions, fetched via the `gh` CLI.

Three signals:
  - ci_rerun:         a person re-ran CI for a commit (one event per commit,
                      however many workflows the re-run covered)
  - manual_dispatch:  a workflow_dispatch run (someone pushed a button)
  - broken_main:      a push turned the default branch red and someone had to
                      fix forward

broken_main is deliberately not "count every failed run". Consecutive failures
of one workflow on the default branch are collapsed into a single episode
ending at the next green run, because three failed pushes in ten minutes is one
person fixing one mistake, not three separate incidents.

Requires an authenticated `gh` and a GitHub remote. Failures are reported
back as a reason string so the caller can degrade gracefully.
"""

import json
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .git_signals import OUT_OF_HOURS_MULTIPLIER, WEIGHTS, is_out_of_hours

# A red default branch is costed by how long it stayed red, not by a fixed
# weight. Floored because even a fast fix is an interruption, capped because
# nobody is hands-on for the whole of an overnight breakage.
BROKEN_MAIN_MIN_MINUTES = 10
BROKEN_MAIN_MAX_MINUTES = 120

# The API returns at most this many runs for one filtered listing, however far
# it is paginated. A window that comes back this full is split and fetched
# again in halves, down to MIN_WINDOW.
API_RESULT_CAP = 1000
MIN_WINDOW = timedelta(hours=1)

_RUN_FIELDS = (
    ".workflow_runs[] | {id, name, event, run_attempt, conclusion,"
    " created_at, head_branch, head_sha,"
    " actor: (.triggering_actor // .actor"
    " | if . then {login, type} else null end)}"
)


class _GhError(Exception):
    """A `gh` call failed; the message is the reason to report."""


def _parse_dt(value):
    # fromisoformat() rejects a trailing 'Z' before Python 3.11
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def offsets_by_sha(commits):
    """Map commit hash -> the author's UTC offset.

    Git records the timezone each commit was authored in; the Actions API does
    not. Pairing a run with the commit it was built from is what lets a 3am
    page be judged as 3am for the person it woke, not for whoever ran the scan.
    """
    offsets = {}
    for c in commits or []:
        try:
            offsets[c.hash] = c.authored_dt.tzinfo
        except (AttributeError, ValueError):
            continue
    return offsets


def _local_time(run, offsets):
    """A run's start time in the timezone of whoever triggered it.

    Falls back to the scanning machine's timezone when the triggering commit
    isn't in the scanned history - an approximation, but the only one available.
    """
    started = _parse_dt(run["created_at"])
    tz = offsets.get(run.get("head_sha")) if offsets else None
    return started.astimezone(tz) if tz else started.astimezone()


def _default_branch(repo_path):
    """The repo's default branch, or None if `gh` can't tell us."""
    try:
        result = subprocess.run(
            ["gh", "api", "repos/{owner}/{repo}", "--jq", ".default_branch"],
            cwd=repo_path, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def detect_broken_main(runs, default_branch, offsets=None):
    """Collapse consecutive failed default-branch runs into red-main episodes.

    An episode opens on the first failure and closes on the next success of the
    same workflow; its cost is how long the branch stayed red. Only closed
    episodes are reported - while the branch is still red the clock is running,
    and re-reporting a growing estimate under the same id would never overwrite
    the row already stored.
    """
    if not default_branch:
        return []

    by_workflow = defaultdict(list)
    for run in runs:
        if run.get("head_branch") != default_branch:
            continue
        # cancelled / skipped / still running aren't verdicts on the branch
        if run.get("conclusion") not in ("success", "failure"):
            continue
        # Scheduled runs, and runs started by another workflow, also report
        # the default branch as theirs. A nightly e2e job failing isn't a
        # commit breaking the branch. Payloads without an event count as pushes.
        if run.get("event", "push") != "push":
            continue
        by_workflow[run.get("name")].append(run)

    events = []
    for name, workflow_runs in by_workflow.items():
        workflow_runs.sort(key=lambda r: r["created_at"])
        episode = []
        for run in workflow_runs:
            if run["conclusion"] == "failure":
                episode.append(run)
            elif episode:
                events.append(
                    _broken_main_event(name, default_branch, episode, run, offsets)
                )
                episode = []
    return events


def _broken_main_event(name, branch, episode, recovery, offsets=None):
    first = episode[0]
    started = _parse_dt(first["created_at"])
    red_minutes = (_parse_dt(recovery["created_at"]) - started).total_seconds() / 60
    minutes = max(BROKEN_MAIN_MIN_MINUTES, min(BROKEN_MAIN_MAX_MINUTES, red_minutes))

    local = _local_time(first, offsets)
    ooh = is_out_of_hours(local)
    if ooh:
        minutes *= OUT_OF_HOURS_MULTIPLIER

    failures = len(episode)
    return {
        "signal": "broken_main",
        "ref": str(first["id"]),
        "date": local.date().isoformat(),
        "author": None,
        "description": "{} red on {} for {} min ({} failed run{})".format(
            name, branch, round(red_minutes), failures, "" if failures == 1 else "s"
        ),
        "out_of_hours": ooh,
        "minutes": round(minutes, 1),
        "detail": {
            "workflow": name,
            "branch": branch,
            "failed_runs": failures,
            "red_minutes": round(red_minutes, 1),
            "recovered_by": str(recovery["id"]),
            # The run API hands us the exact commit each run was built from, so
            # the culprit doesn't have to be guessed from a time window.
            "broken_by": first.get("head_sha"),
            "fixed_by": recovery.get("head_sha"),
        },
    }


def _is_bot_actor(run):
    """Whether the run was triggered by a bot rather than a human.

    Missing actor metadata is treated as non-bot so older payloads and tests
    without actor fields keep behaving as before.
    """
    actor = run.get("triggering_actor") or run.get("actor")
    if not actor:
        return False
    if isinstance(actor, dict):
        if str(actor.get("type") or "").lower() == "bot":
            return True
        login = str(actor.get("login") or "")
    else:
        login = str(actor)
    return login.lower().endswith("[bot]")


def _fetch_runs(repo_path, start, end):
    """Every run created between two instants, as far as one listing goes."""
    created = "{}..{}".format(
        start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    try:
        result = subprocess.run(
            [
                "gh", "api", f"repos/{{owner}}/{{repo}}/actions/runs?created={created}",
                "--paginate", "--jq", _RUN_FIELDS,
            ],
            cwd=repo_path, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )
    except FileNotFoundError:
        raise _GhError("gh CLI not installed") from None
    except subprocess.TimeoutExpired:
        raise _GhError("gh API call timed out") from None
    if result.returncode != 0:
        raise _GhError((result.stderr or "gh api failed").strip().splitlines()[0])
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def _fetch_window(repo_path, start, end):
    """Runs in a window, splitting it while the API's result cap is in the way.

    Returns (runs, truncated). truncated means a window of MIN_WINDOW still came
    back full, so some of its runs are missing.
    """
    runs = _fetch_runs(repo_path, start, end)
    if len(runs) < API_RESULT_CAP:
        return runs, False
    if end - start <= MIN_WINDOW:
        return runs, True
    middle = start + (end - start) / 2
    middle = middle.replace(microsecond=0)
    older, older_cut = _fetch_window(repo_path, start, middle)
    # The range is inclusive at both ends, to the second
    newer, newer_cut = _fetch_window(repo_path, middle + timedelta(seconds=1), end)
    return older + newer, older_cut or newer_cut


def _rerun_events(runs, offsets):
    """One ci_rerun event per commit a person re-ran CI for.

    "Re-run all jobs" on a pull request re-runs every workflow at once, and each
    comes back as its own run with run_attempt 2. That is one person waiting on
    one commit, so the runs are grouped by the commit they were built from.
    Re-runs a bot started cost nobody any time and are left out.
    """
    groups = defaultdict(list)
    for run in runs:
        if run.get("run_attempt", 1) > 1 and not _is_bot_actor(run):
            groups[run.get("head_sha") or "run:{}".format(run["id"])].append(run)

    events = []
    for group in groups.values():
        group.sort(key=lambda r: (r["created_at"], r["id"]))
        first = group[0]
        attempts = max(r["run_attempt"] for r in group)
        # Local time, like every other signal: a 3am re-run is someone's night,
        # and the UTC calendar date can land on the wrong day either way.
        started = _local_time(first, offsets)
        ooh = is_out_of_hours(started)
        amplifier = OUT_OF_HOURS_MULTIPLIER if ooh else 1
        if len(group) == 1:
            description = f"{first['name']} re-run (attempt {attempts})"
        else:
            description = "{} workflows re-run on {} (attempt {})".format(
                len(group), str(first.get("head_sha") or "")[:7], attempts
            )
        events.append({
            "signal": "ci_rerun",
            # the earliest run, so a rescan finds the same event
            "ref": str(first["id"]),
            "date": started.date().isoformat(),
            "author": None,
            "description": description,
            "out_of_hours": ooh,
            "minutes": WEIGHTS["ci_rerun"] * (attempts - 1) * amplifier,
            "detail": {
                "attempts": attempts,
                "conclusion": first.get("conclusion"),
                "workflows": sorted({str(r.get("name")) for r in group}),
            },
        })
    return events


def scan(repo_path, days_back=30, commits=None, notes=None):
    """Return (events, skip_reason). skip_reason is None on success.

    Pass the repo's commits to score out-of-hours work in the timezone of the
    person who triggered each run rather than the scanning machine's. Pass a
    list as notes to be told when the result is incomplete.
    """
    repo_path = Path(repo_path).resolve()
    offsets = offsets_by_sha(commits)
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = (end - timedelta(days=days_back)).replace(hour=0, minute=0, second=0)
    try:
        fetched, truncated = _fetch_window(repo_path, start, end)
    except _GhError as e:
        return [], str(e)
    if truncated and notes is not None:
        notes.append(
            "more than {} workflow runs in one hour; some runs are missing".format(API_RESULT_CAP)
        )

    # Windows are fetched separately, so guard against a run listed twice
    runs = list({run["id"]: run for run in fetched}.values())

    events = _rerun_events(runs, offsets)
    for run in runs:
        started = _local_time(run, offsets)
        ooh = is_out_of_hours(started)
        amplifier = OUT_OF_HOURS_MULTIPLIER if ooh else 1
        if run.get("event") == "workflow_dispatch" and not _is_bot_actor(run):
            events.append({
                "signal": "manual_dispatch",
                "ref": str(run["id"]),
                "date": started.date().isoformat(),
                "author": None,
                "description": f"{run['name']} triggered manually",
                "out_of_hours": ooh,
                "minutes": WEIGHTS["manual_dispatch"] * amplifier,
                "detail": {"conclusion": run.get("conclusion")},
            })

    # A repo with no default branch we can resolve still gets the other signals.
    events += detect_broken_main(runs, _default_branch(repo_path), offsets)
    return events, None
