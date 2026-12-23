#!/usr/bin/env python3
"""Shows a failed job in the private dashboard's open-decisions list, once, and clears it when the job works again.
Usage: alert.py <job name> <success|failure>"""
import json
import sys

import store

LOG = "6qQUWYLZAp8gIDVP"


def main(job, result):
    if not store.ready():
        return 1
    key = f"github-{job.lower().replace(' ', '-')}-failed"
    last = ""
    for r in sorted(store.rows(LOG, ("niche", "eq", "decision")), key=lambda r: r["id"]):
        try:
            if json.loads(r.get("detail") or "{}").get("id") == key:
                last = r["event"]
        except ValueError:
            pass
    if result == "success" and last == "decision_open":
        event, detail = "decision_done", {"id": key, "answer": "Working again", "thread": "Research"}
    elif result == "failure" and last != "decision_open":
        event, detail = "decision_open", {
            "id": key, "thread": "Research", "due": store.now()[:10],
            "q": f"MAJOR ISSUE: the automatic research job '{job}' failed on GitHub, so new firms may not be coming in. OK for Claude to fix it?",
            "opts": ["Yes, fix it", "Leave it"], "tip": "Open the Research thread and say: fix the failed research job"}
    else:
        print("dashboard: nothing to change")
        return 0
    store.insert(LOG, [{"ts": store.now(), "event": event, "email": "", "niche": "decision", "detail": json.dumps(detail)}])
    print(f"dashboard: {event}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
