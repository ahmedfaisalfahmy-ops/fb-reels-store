#!/usr/bin/env python3
"""Commit the run's results without losing to a concurrent push.

The problem this solves: a run checks out main, spends minutes downloading, and
by the time it pushes, the collector (or anyone) has pushed to main, so a plain
`git push` is rejected and the run's index is lost even though the releases were
created. So instead of pushing our checkout, we take the current remote head as
the base, re-apply only the files this run owns, and retry.

Rules it follows:
- data.json is generated from the releases, so it always wins: our copy replaces the remote one.
- queue.json belongs to whoever writes links. We only remove the items this run
  completed (status.json's "completed" list); anything added remotely meanwhile stays.
- status.json is merged: the remote's entries survive, ours are layered on top.
"""
import json
import subprocess
import sys
import time


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def item_key(item):
    return str(item.get("rid") or item.get("url") or "")


def read_remote(path, default):
    r = git("show", "origin/main:%s" % path)
    if r.returncode != 0 or not r.stdout.strip():
        return default
    try:
        return json.loads(r.stdout)
    except Exception:
        return default


def main():
    try:
        local_status = json.load(open("status.json", encoding="utf-8"))
    except Exception:
        local_status = {}
    data_bytes = open("data.json", "rb").read()
    completed = set(local_status.get("completed") or [])

    for attempt in range(1, 6):
        if git("fetch", "origin", "main").returncode != 0:
            print("fetch failed, retrying")
            time.sleep(3)
            continue

        remote_queue = read_remote("queue.json", {"items": []})
        remote_status = read_remote("status.json", {"items": {}})

        remote_queue["items"] = [i for i in remote_queue.get("items", [])
                                 if item_key(i) not in completed]
        merged_items = dict(remote_status.get("items") or {})
        merged_items.update(local_status.get("items") or {})
        out_status = {
            "items": merged_items,
            "last_run": local_status.get("last_run"),
            "failures": local_status.get("failures", 0),
            "completed": local_status.get("completed", []),
        }

        if git("reset", "--hard", "origin/main").returncode != 0:
            print("reset failed, retrying")
            time.sleep(3)
            continue

        open("queue.json", "w", encoding="utf-8").write(
            json.dumps(remote_queue, ensure_ascii=False, indent=1))
        open("status.json", "w", encoding="utf-8").write(
            json.dumps(out_status, ensure_ascii=False, indent=1))
        open("data.json", "wb").write(data_bytes)

        git("add", "data.json", "queue.json", "status.json")
        if git("diff", "--cached", "--quiet").returncode == 0:
            print("nothing changed")
            return 0
        commit = git("-c", "user.name=reels-bot",
                     "-c", "user.email=reels-bot@users.noreply.github.com",
                     "commit", "-m", "collect %s [skip collect]" % time.strftime("%Y-%m-%dT%H:%M"))
        if commit.returncode != 0:
            print("commit failed (attempt %d): %s" % (attempt, (commit.stderr or commit.stdout).strip()[:300]))
            time.sleep(3)
            continue
        push = git("push", "origin", "HEAD:main")
        if push.returncode == 0:
            print("pushed on attempt %d" % attempt)
            return 0
        print("push rejected (attempt %d): %s" % (attempt, (push.stderr or "").strip()[:200]))
        time.sleep(3)

    print("could not push after 5 attempts")
    return 1


if __name__ == "__main__":
    sys.exit(main())
