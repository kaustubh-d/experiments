#!/usr/bin/env python3
"""Generate a self-contained Gantt report (report.html) of Jira EPICs
(on-premise Jira Server / Data Center, REST API v2).

Usage:
    export JIRA_URL="https://jira.mycompany.com"
    export JIRA_TOKEN="<personal access token>"
    python jira_epic_report.py                  # real Jira, planned dates
    python jira_epic_report.py --ignore-dates   # bar length estimated from task count
    python jira_epic_report.py --mock           # no Jira calls, uses mock_data.json

Only standard-library modules are used.
"""

import argparse
import html
import json
import os
import re
import ssl
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

# ----------------------------------------------------------------------------
# Configuration (override with environment variables where shown)
# ----------------------------------------------------------------------------
# Jira Server / Data Center base URL, including the context path if any
# (e.g. https://jira.mycompany.com or https://mycompany.com/jira).
JIRA_URL = os.environ.get("JIRA_URL", "https://jira.mycompany.com")
JIRA_TOKEN = os.environ.get("JIRA_TOKEN", "")   # Personal Access Token (Jira 8.14+)
API_BASE = "/rest/api/2"                        # Server/DC REST API version

# TLS: on-prem Jira often uses an internal CA. Point to its PEM bundle, or set
# JIRA_VERIFY_SSL=false (not recommended) to skip verification.
CA_BUNDLE = os.environ.get("JIRA_CA_BUNDLE", "")
VERIFY_SSL = os.environ.get("JIRA_VERIFY_SSL", "true").lower() != "false"

EPIC_LABELS = os.environ.get("EPIC_LABELS", "release-1,roadmap").split(",")
EPIC_JQL = 'issuetype = Epic AND labels in ({labels})'
# How tasks are linked to an epic on Server/DC (Epic Link custom field).
TASKS_JQL = '"Epic Link" = {epic}'

# Planned start / end of an EPIC. Each may be a field name ("Start date") or an
# id ("customfield_10015"). Set to an empty string to not use that field at all.
# Dates are optional: anything missing or invalid falls back to an estimate.
START_FIELD = os.environ.get("EPIC_START_FIELD", "Start date")
END_FIELD = os.environ.get("EPIC_END_FIELD", "duedate")

# Actual start / end of an EPIC (same rules as above; all four are optional and a
# field that does not exist in your Jira is skipped with a warning).
#   - actual start empty            -> EPIC not started, no actual bar
#   - actual start set, end empty   -> in progress, actual bar runs up to today
#   - both set                      -> finished, actual bar spans start..end
# Tip: "resolutiondate" is a handy built-in actual end for resolved EPICs.
ACTUAL_START_FIELD = os.environ.get("EPIC_ACTUAL_START_FIELD", "Actual start")
ACTUAL_END_FIELD = os.environ.get("EPIC_ACTUAL_END_FIELD", "Actual end")

# Estimated bar length, used when dates are missing/invalid or ignored:
#   days = max(MIN_DURATION_DAYS, number_of_tasks * DAYS_PER_TASK)
DAYS_PER_TASK = 3
MIN_DURATION_DAYS = 14

OUTPUT_FILE = "report.html"
MOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mock_data.json")
PAGE_SIZE = 100

# Global state map: add custom "completed" statuses here (compare lower-case).
COMPLETED_STATES = {"completed", "done"}


# ----------------------------------------------------------------------------
# Jira access (real)
# ----------------------------------------------------------------------------
def _ssl_context():
    if not VERIFY_SSL:
        return ssl._create_unverified_context()
    return ssl.create_default_context(cafile=CA_BUNDLE or None)


def jira_get(path, params=None):
    """GET a Jira REST endpoint and return parsed JSON."""
    url = f"{JIRA_URL.rstrip('/')}{API_BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {JIRA_TOKEN}",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as resp:
        return json.load(resp)


# ----------------------------------------------------------------------------
# Jira access (mock) - answers the same two calls from a JSON file
# ----------------------------------------------------------------------------
def make_mock_get(mock_file):
    """Return a function with the same signature as jira_get() that serves
    /field and /search from mock_file instead of calling Jira."""
    with open(mock_file, encoding="utf-8") as fh:
        data = json.load(fh)

    def mock_get(path, params=None):
        params = params or {}
        if path == "/field":
            return data["fields"]

        if path == "/search":
            jql = params.get("jql", "")
            link = re.search(r'"Epic Link"\s*=\s*(\S+)', jql)
            if link:                                    # tasks of one epic
                statuses = data["tasks"].get(link.group(1), [])
                issues = [{"key": f"{link.group(1)}-T{i + 1}",
                           "fields": {"status": {"name": s}}}
                          for i, s in enumerate(statuses)]
            else:                                       # epics filtered by label
                wanted = set(re.findall(r'"([^"]+)"', jql.split(" in ", 1)[-1]))
                issues = [e for e in data["epics"]
                          if wanted & set(e["fields"].get("labels", []))]
            start = int(params.get("startAt", 0))
            size = int(params.get("maxResults", PAGE_SIZE))
            return {"total": len(issues), "startAt": start,
                    "issues": issues[start:start + size]}

        raise ValueError(f"mock does not support {path}")

    return mock_get


# The function used for all Jira calls; main() swaps it for the mock.
api_get = jira_get


# ----------------------------------------------------------------------------
# Jira queries
# ----------------------------------------------------------------------------
def resolve_field(name_or_id):
    """Return the field id for a field name (or the id itself if already one).
    Returns None for an empty setting or, with a warning, an unknown field."""
    if not name_or_id:
        return None
    for f in api_get("/field"):
        if name_or_id in (f["id"], f["name"]):
            return f["id"]
    print(f"Warning: Jira field {name_or_id!r} not found - skipping it.")
    return None


def search_issues(jql, fields):
    """Return all issues for a JQL query (startAt/maxResults pagination)."""
    issues, start_at = [], 0
    while True:
        data = api_get("/search", {"jql": jql, "fields": ",".join(fields),
                                   "startAt": start_at, "maxResults": PAGE_SIZE})
        batch = data.get("issues", [])
        issues.extend(batch)
        start_at += len(batch)
        if not batch or start_at >= data.get("total", 0):
            return issues


def fetch_epics(date_fields):
    labels = ",".join(f'"{l.strip()}"' for l in EPIC_LABELS if l.strip())
    return search_issues(EPIC_JQL.format(labels=labels),
                         ["summary", "created"] + date_fields)


def fetch_tasks(epic_key):
    return search_issues(TASKS_JQL.format(epic=epic_key), ["status"])


# ----------------------------------------------------------------------------
# Data processing
# ----------------------------------------------------------------------------
def parse_date(value):
    """Parse ISO dates/datetimes ('2026-10-01...') or Jira's '01/Oct/26' style.
    Returns None for empty or unparseable values."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        pass
    try:
        return datetime.strptime(str(value).split()[0], "%d/%b/%y").date()
    except ValueError:
        return None


def estimated_days(total_tasks):
    return max(MIN_DURATION_DAYS, total_tasks * DAYS_PER_TASK)


def completion(tasks):
    """Return (done, total, percent) for a list of task issues."""
    total = len(tasks)
    done = sum(1 for t in tasks
               if t["fields"]["status"]["name"].strip().lower() in COMPLETED_STATES)
    return done, total, (100.0 * done / total if total else 0.0)


def build_rows(ignore_dates=False):
    """One row per EPIC with planned (start/end) and actual (a_start/a_end) dates.

    'estimated' is True when the planned bar length comes from the task count
    rather than from valid planned dates. 'a_open' is True for an EPIC that has
    started but not finished. With ignore_dates, all dates are skipped."""
    ids = {key: resolve_field(name) for key, name in
           (("ps", START_FIELD), ("pe", END_FIELD),
            ("as", ACTUAL_START_FIELD), ("ae", ACTUAL_END_FIELD))}
    today = date.today()

    def field_date(fields, key):
        return parse_date(fields.get(ids[key])) if ids[key] else None

    rows = []
    for epic in fetch_epics([i for i in ids.values() if i]):
        f = epic["fields"]
        done, total, pct = completion(fetch_tasks(epic["key"]))
        length = timedelta(days=estimated_days(total))
        a_start = a_end = None

        if ignore_dates:
            start, end, estimated = today, today + length, True
        else:
            a_start, a_end = field_date(f, "as"), field_date(f, "ae")
            if a_start is None:
                a_end = None                      # an end without a start is meaningless
            elif a_end is not None and a_end < a_start:
                a_end = None                      # invalid end: treat as still running
            start = field_date(f, "ps") or a_start \
                or parse_date(f.get("created")) or today
            end = field_date(f, "pe")
            estimated = end is None or end < start      # missing or invalid end
            if estimated:
                end = start + length

        rows.append({"key": epic["key"], "summary": f.get("summary", ""),
                     "start": start, "end": end, "estimated": estimated,
                     "a_start": a_start, "a_end": a_end,
                     "a_open": a_start is not None and a_end is None,
                     "done": done, "total": total, "pct": pct})
    return rows


# ----------------------------------------------------------------------------
# HTML rendering (no external assets)
# ----------------------------------------------------------------------------
CSS = """
body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222}
h1{font-size:20px}
.gantt{border:1px solid #ccc;border-radius:6px;overflow:hidden}
.row{display:flex;border-bottom:1px solid #eee;height:44px;align-items:center}
.row.head{background:#f5f5f5;font-size:12px;height:28px}
.label{width:300px;flex:none;padding:0 10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:13px}
.track{position:relative;flex:1;height:100%}
.tick{position:absolute;top:0;bottom:0;border-left:1px solid #ddd;padding-left:4px;font-size:11px;line-height:28px;color:#666}
.row:not(.head) .tick{line-height:0}
.bar{position:absolute;top:5px;height:21px;box-sizing:border-box;background:#cfd8e6;border-radius:4px;overflow:hidden}
.actual{position:absolute;top:30px;height:8px;background:#ef6c00;border-radius:3px}
.actual.open{background:linear-gradient(90deg,#ef6c00 65%,rgba(239,108,0,.2))}
.bar.est{border:1px dashed #7a8aa3}
.fill{height:100%;background:#2e7d32}
.bar span{position:absolute;left:6px;top:0;line-height:21px;font-size:11px;color:#111;white-space:nowrap}
.today{position:absolute;top:0;bottom:0;border-left:2px dashed #d32f2f}
.legend{margin-top:10px;font-size:12px;color:#555}
.legend i{display:inline-block;width:12px;height:12px;margin:0 4px 0 12px;vertical-align:middle}
.note{margin-top:6px;font-size:12px;color:#555}
"""


def month_starts(first, last):
    d = first.replace(day=1)
    while d <= last:
        yield d
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def axis_ticks(t0, t1, relative):
    """(date, label) pairs: months on a calendar axis, '+Nd' on a relative one."""
    if not relative:
        return [(m, f"{m:%b %Y}") for m in month_starts(t0, t1)]
    span = (t1 - t0).days
    step = next((s for s in (7, 14, 30, 60, 90, 180) if span / s <= 12), 365)
    return [(t0 + timedelta(days=n), f"+{n}d") for n in range(0, span + 1, step)]


def render(rows, ignore_dates=False):
    if not rows:
        return "<html><body><p>No epics found.</p></body></html>"

    today = date.today()

    def actual_end(r):    # an open actual bar runs up to today
        return r["a_end"] or max(today, r["a_start"])

    starts = [r["start"] for r in rows] + [r["a_start"] for r in rows if r["a_start"]]
    ends = [r["end"] for r in rows] + [actual_end(r) for r in rows if r["a_start"]]
    if ignore_dates:      # all bars start together; the axis is relative days
        t0, t1 = min(starts), max(ends) + timedelta(days=2)
    else:
        t0, t1 = min(starts) - timedelta(days=3), max(ends) + timedelta(days=3)
    span = (t1 - t0).days or 1

    def pos(d):
        return 100.0 * (d - t0).days / span

    ticks_list = [(d, lbl) for d, lbl in axis_ticks(t0, t1, ignore_dates)
                  if 0 <= pos(d) <= 94]     # drop labels that would overlap or be clipped
    ticks = "".join(f'<div class="tick" style="left:{max(pos(d), 0):.2f}%">{lbl}</div>'
                    for d, lbl in ticks_list)
    grid = "".join(f'<div class="tick" style="left:{max(pos(d), 0):.2f}%"></div>'
                   for d, _ in ticks_list)
    today_line = ("" if ignore_dates or not t0 <= today <= t1
                  else f'<div class="today" style="left:{pos(today):.2f}%"></div>')

    out = [f'<div class="row head"><div class="label"><b>EPIC</b></div>'
           f'<div class="track">{ticks}{today_line}</div></div>']
    for r in rows:
        left = pos(r["start"])
        width = max(pos(r["end"]) - left, 0.5)
        label = html.escape(f'{r["key"]}  {r["summary"]}')
        when = ("estimated length "
                f'{(r["end"] - r["start"]).days} days' if r["estimated"]
                else f'{r["start"]} to {r["end"]}')
        tip = f'{r["key"]}: {when}, {r["done"]}/{r["total"]} tasks done ({r["pct"]:.0f}%)'
        cls = "bar est" if r["estimated"] else "bar"

        actual = ""
        if r["a_start"]:
            a_left = pos(r["a_start"])
            a_width = max(pos(actual_end(r)) - a_left, 0.5)
            if r["a_open"]:
                a_tip = f'Actual: started {r["a_start"]}, in progress'
            else:
                a_tip = f'Actual: {r["a_start"]} to {r["a_end"]}'
                if not r["estimated"]:      # compare finish with the planned end
                    slip = (r["a_end"] - r["end"]).days
                    a_tip += (f', {slip} day(s) late' if slip > 0 else
                              f', {-slip} day(s) early' if slip < 0 else ', on time')
            a_cls = "actual open" if r["a_open"] else "actual"
            actual = (f'<div class="{a_cls}" style="left:{a_left:.2f}%;width:{a_width:.2f}%" '
                      f'title="{html.escape(a_tip)}"></div>')
        else:
            tip += "; actual: not started" if not ignore_dates else ""

        out.append(
            f'<div class="row"><div class="label" title="{label}">{label}</div>'
            f'<div class="track">{grid}{today_line}'
            f'<div class="{cls}" style="left:{left:.2f}%;width:{width:.2f}%" title="{html.escape(tip)}">'
            f'<div class="fill" style="width:{r["pct"]:.1f}%"></div>'
            f'<span>{r["pct"]:.0f}% ({r["done"]}/{r["total"]})</span></div>{actual}</div></div>')

    note = ""
    if ignore_dates:
        note = (f"<div class='note'>Planned and actual dates ignored. Bar length is estimated as "
                f"max({MIN_DURATION_DAYS}, tasks &times; {DAYS_PER_TASK}) days; "
                f"the axis shows days from the start.</div>")
    elif any(r["estimated"] for r in rows):
        note = ("<div class='note'>Dashed bars have a missing or invalid end date; "
                "their length is estimated from the task count.</div>")

    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>EPIC Report</title>"
            f"<style>{CSS}</style></head><body>"
            f"<h1>EPIC progress &ndash; labels: {html.escape(', '.join(EPIC_LABELS))}</h1>"
            f"<div class='gantt'>{''.join(out)}</div>"
            f"<div class='legend'><i style='background:#2e7d32'></i>Completed"
            f"<i style='background:#cfd8e6'></i>Remaining (planned bar)"
            + ("" if ignore_dates else
               "<i style='background:#ef6c00'></i>Actual (fading end = in progress)"
               "<i style='background:#d32f2f'></i>Today")
            + f" &middot; generated {today}</div>{note}</body></html>")


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(description="Generate a Jira EPIC Gantt report.")
    p.add_argument("--mock", action="store_true",
                   help="use mock data instead of calling the Jira REST API")
    p.add_argument("--mock-file", default=MOCK_FILE, help="mock data JSON (default: %(default)s)")
    p.add_argument("--ignore-dates", action="store_true",
                   default=os.environ.get("IGNORE_DATES", "").lower() == "true",
                   help="ignore planned and actual dates; size bars from task count")
    p.add_argument("--output", default=OUTPUT_FILE, help="output file (default: %(default)s)")
    return p.parse_args()


def main():
    global api_get
    args = parse_args()

    if args.mock:
        api_get = make_mock_get(args.mock_file)
    elif not JIRA_TOKEN:
        raise SystemExit("Set the JIRA_TOKEN environment variable (or use --mock).")

    rows = build_rows(args.ignore_dates)
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(render(rows, args.ignore_dates))
    print(f"Wrote {args.output} with {len(rows)} epic(s)"
          f"{' [mock data]' if args.mock else ''}"
          f"{' [dates ignored]' if args.ignore_dates else ''}.")


if __name__ == "__main__":
    main()
