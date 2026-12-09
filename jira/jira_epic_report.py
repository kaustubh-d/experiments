#!/usr/bin/env python3
"""Generate a self-contained Gantt report (report.html) of Jira EPICs
(on-premise Jira Server / Data Center, REST API v2).

Usage:
    export JIRA_URL="https://jira.mycompany.com"
    export JIRA_TOKEN="<access token>"
    python jira_epic_report.py

Only standard-library modules are used.
"""

import html
import json
import os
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
# id ("customfield_10015"); names are resolved through /rest/api/2/field.
START_FIELD = os.environ.get("EPIC_START_FIELD", "Start date")
END_FIELD = os.environ.get("EPIC_END_FIELD", "duedate")
DEFAULT_DURATION_DAYS = 14   # used when an epic has no end date

OUTPUT_FILE = "report.html"
PAGE_SIZE = 100

# Global state map: add custom "completed" statuses here (compare lower-case).
COMPLETED_STATES = {"completed", "done"}


# ----------------------------------------------------------------------------
# Jira access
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


def resolve_field(name_or_id):
    """Return the field id for a field name (or the id itself if already one)."""
    for f in jira_get("/field"):
        if name_or_id in (f["id"], f["name"]):
            return f["id"]
    raise SystemExit(f"Jira field not found: {name_or_id!r}")


def search_issues(jql, fields):
    """Return all issues for a JQL query (startAt/maxResults pagination)."""
    issues, start_at = [], 0
    while True:
        data = jira_get("/search", {"jql": jql, "fields": ",".join(fields),
                                    "startAt": start_at, "maxResults": PAGE_SIZE})
        batch = data.get("issues", [])
        issues.extend(batch)
        start_at += len(batch)
        if not batch or start_at >= data.get("total", 0):
            return issues


def fetch_epics(start_id, end_id):
    labels = ",".join(f'"{l.strip()}"' for l in EPIC_LABELS if l.strip())
    return search_issues(EPIC_JQL.format(labels=labels),
                         ["summary", "created", start_id, end_id])


def fetch_tasks(epic_key):
    return search_issues(TASKS_JQL.format(epic=epic_key), ["status"])


# ----------------------------------------------------------------------------
# Data processing
# ----------------------------------------------------------------------------
def parse_date(value):
    """Parse ISO dates/datetimes ('2026-10-01...') or Jira's '01/Oct/26' style."""
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return datetime.strptime(value.split()[0], "%d/%b/%y").date()


def completion(tasks):
    """Return (done, total, percent) for a list of task issues."""
    total = len(tasks)
    done = sum(1 for t in tasks
               if t["fields"]["status"]["name"].strip().lower() in COMPLETED_STATES)
    return done, total, (100.0 * done / total if total else 0.0)


def build_rows():
    start_id, end_id = resolve_field(START_FIELD), resolve_field(END_FIELD)
    rows = []
    for epic in fetch_epics(start_id, end_id):
        f = epic["fields"]
        start = parse_date(f.get(start_id)) or parse_date(f.get("created")) or date.today()
        end = parse_date(f.get(end_id)) or start + timedelta(days=DEFAULT_DURATION_DAYS)
        end = max(end, start)
        done, total, pct = completion(fetch_tasks(epic["key"]))
        rows.append({"key": epic["key"], "summary": f.get("summary", ""),
                     "start": start, "end": end,
                     "done": done, "total": total, "pct": pct})
    return rows


# ----------------------------------------------------------------------------
# HTML rendering (no external assets)
# ----------------------------------------------------------------------------
CSS = """
body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222}
h1{font-size:20px}
.gantt{border:1px solid #ccc;border-radius:6px;overflow:hidden}
.row{display:flex;border-bottom:1px solid #eee;height:36px;align-items:center}
.row.head{background:#f5f5f5;font-size:12px;height:28px}
.label{width:300px;flex:none;padding:0 10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:13px}
.track{position:relative;flex:1;height:100%}
.tick{position:absolute;top:0;bottom:0;border-left:1px solid #ddd;padding-left:4px;font-size:11px;line-height:28px;color:#666}
.row:not(.head) .tick{line-height:0}
.bar{position:absolute;top:8px;height:20px;background:#cfd8e6;border-radius:4px;overflow:hidden}
.fill{height:100%;background:#2e7d32}
.bar span{position:absolute;left:6px;top:0;line-height:20px;font-size:11px;color:#111;white-space:nowrap}
.today{position:absolute;top:0;bottom:0;border-left:2px dashed #d32f2f}
.legend{margin-top:10px;font-size:12px;color:#555}
.legend i{display:inline-block;width:12px;height:12px;margin:0 4px 0 12px;vertical-align:middle}
"""


def month_starts(first, last):
    d = first.replace(day=1)
    while d <= last:
        yield d
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def render(rows):
    if not rows:
        return "<html><body><p>No epics found.</p></body></html>"

    t0 = min(r["start"] for r in rows) - timedelta(days=3)
    t1 = max(r["end"] for r in rows) + timedelta(days=3)
    span = (t1 - t0).days or 1

    def pos(d):
        return 100.0 * (d - t0).days / span

    ticks = "".join(
        f'<div class="tick" style="left:{max(pos(m), 0):.2f}%">{m:%b %Y}</div>'
        for m in month_starts(t0, t1))
    grid = "".join(  # same month gridlines, without labels, for the data rows
        f'<div class="tick" style="left:{max(pos(m), 0):.2f}%"></div>'
        for m in month_starts(t0, t1))
    today = date.today()
    today_line = f'<div class="today" style="left:{pos(today):.2f}%"></div>' if t0 <= today <= t1 else ""

    out = [f'<div class="row head"><div class="label"><b>EPIC</b></div>'
           f'<div class="track">{ticks}{today_line}</div></div>']
    for r in rows:
        left = pos(r["start"])
        width = max(pos(r["end"]) - left, 0.5)
        label = html.escape(f'{r["key"]}  {r["summary"]}')
        tip = (f'{r["key"]}: {r["start"]} to {r["end"]}, '
               f'{r["done"]}/{r["total"]} tasks done ({r["pct"]:.0f}%)')
        out.append(
            f'<div class="row"><div class="label" title="{html.escape(label)}">{label}</div>'
            f'<div class="track">{grid}{today_line}'
            f'<div class="bar" style="left:{left:.2f}%;width:{width:.2f}%" title="{html.escape(tip)}">'
            f'<div class="fill" style="width:{r["pct"]:.1f}%"></div>'
            f'<span>{r["pct"]:.0f}% ({r["done"]}/{r["total"]})</span></div></div></div>')

    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>EPIC Report</title>"
            f"<style>{CSS}</style></head><body>"
            f"<h1>EPIC progress &ndash; labels: {html.escape(', '.join(EPIC_LABELS))}</h1>"
            f"<div class='gantt'>{''.join(out)}</div>"
            f"<div class='legend'><i style='background:#2e7d32'></i>Completed"
            f"<i style='background:#cfd8e6'></i>Remaining"
            f"<i style='background:#d32f2f'></i>Today &middot; generated {today}</div>"
            f"</body></html>")


def main():
    if not JIRA_TOKEN:
        raise SystemExit("Set the JIRA_TOKEN environment variable.")
    rows = build_rows()
    with open(OUTPUT_FILE, "w", encoding="utf-8") as fh:
        fh.write(render(rows))
    print(f"Wrote {OUTPUT_FILE} with {len(rows)} epic(s).")


if __name__ == "__main__":
    main()
