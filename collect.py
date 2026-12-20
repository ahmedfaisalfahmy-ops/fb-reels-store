#!/usr/bin/env python3
"""Fetch queued reels, store each one as a release asset, rebuild data.json.

Runs inside GitHub Actions with the repo's own GITHUB_TOKEN, so there is no
server and no stored secret. The releases are the source of truth: data.json
is rebuilt from them at the end of every run.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = os.environ.get("GITHUB_REPOSITORY", "ahmedfaisalfahmy-ops/fb-reels-store")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
API = "https://api.github.com"
UPLOAD = "https://uploads.github.com"
QUEUE = Path("queue.json")
STATUS = Path("status.json")
DATA = Path("data.json")
RETRY_ONLY = "--retry-only" in sys.argv

# Limits are per batch kind. A normal reel batch keeps the small, fast profile it has
# always had; an episode batch (long videos) gets the large profile. The queue says which
# kind it is, so the episode numbers never slow the reel pipeline down.
#   queue.json: {"kind": "episodes", "items": [...]}   (batch default, optional)
#   item:       {"kind": "episode", ...}               (overrides the batch default)
# Anything missing or unrecognised is treated as a reel.
PROFILES = {
    "reels": {
        "per_run": int(os.environ.get("MAX_PER_RUN", "40")),
        "max_mb": int(os.environ.get("MAX_MB", "400")),
        "item_seconds": int(os.environ.get("ITEM_SECONDS", "300")),
        "run_seconds": int(os.environ.get("MAX_RUN_SECONDS", "1800")),
        # A short reel usually has a muxed progressive file; taking it avoids a merge.
        "format": "b[width<=720]/hd/sd/bv*[width<=720]+ba/b",
    },
    "episodes": {
        "per_run": int(os.environ.get("EPISODES_PER_RUN", "12")),
        "max_mb": int(os.environ.get("EPISODES_MAX_MB", "900")),
        "item_seconds": int(os.environ.get("EPISODES_ITEM_SECONDS", "1800")),
        "run_seconds": int(os.environ.get("EPISODES_RUN_SECONDS", "7200")),
        # iPhone playback decides this: H.264 first, AV1 only when no H.264 path exists.
        # 1) 720p-or-under H.264 video + AAC audio, merged. 2) else the muxed progressive
        # file (Facebook's hd/sd, which is where the H.264 copy lives on long uploads that
        # offer only AV1 as separate streams). 3) else the best pair under 720p, any codec.
        "format": ("bv*[height<=720][vcodec^=avc1]+ba[acodec^=mp4a]"
                   "/b[width<=720]/hd/sd"
                   "/bv*[height<=720]+ba/b[height<=720]"),
    },
}
EPISODE_WORDS = ("episode", "episodes", "long", "full", "حلقة", "حلقات")
RETRY_AFTER_MIN = int(os.environ.get("RETRY_AFTER_MIN", "120"))
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "4"))
RID_RE = re.compile(r"(?:/reel/|/reels/|/videos/)(\d{8,25})|[?&]v=(\d{8,25})")


def log(*a):
    print(*a, flush=True)


def gh(path, method="GET", data=None, ctype="application/json"):
    body = data if isinstance(data, (bytes, type(None))) else json.dumps(data).encode()
    req = urllib.request.Request(API + path, method=method, data=body, headers={
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": ctype,
    })
    with urllib.request.urlopen(req, timeout=180) as r:
        raw = r.read()
        return json.loads(raw) if raw.strip() else {}


def upload_asset(release_id, name, path, ctype):
    url = "%s/repos/%s/releases/%s/assets?name=%s" % (UPLOAD, REPO, release_id, urllib.parse.quote(name))
    data = Path(path).read_bytes()
    req = urllib.request.Request(url, method="POST", data=data, headers={
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/vnd.github+json",
        "Content-Type": ctype,
        "Content-Length": str(len(data)),
    })
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read() or b"{}")


def reel_id(url):
    m = RID_RE.search(url or "")
    return (m.group(1) or m.group(2) or "") if m else ""


def is_direct(url):
    return bool(re.search(r"\.mp4(\?|$)", url or "", re.I)) or "fbcdn" in (url or "")


def frame_stats(path):
    """(mean brightness, share of non-black pixels) straight from ffmpeg."""
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=8:8",
                            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                           capture_output=True, timeout=60)
        px = list(r.stdout or b"")
        if px:
            return sum(px) / float(len(px)), sum(1 for v in px if v > 40) / float(len(px))
    except Exception:
        pass
    return -1.0, 0.0


def make_poster(video, out):
    """The most visible frame, not the first one."""
    dur = 0.0
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(video)], capture_output=True, timeout=60)
        dur = float((p.stdout or b"0").strip() or 0)
    except Exception:
        dur = 0.0
    marks = [dur * f for f in (0.06, 0.18, 0.32, 0.48, 0.64, 0.8)] if dur > 2 else [0.0, 0.3]
    best = None
    for i, t in enumerate(marks):
        cand = out.with_name("%s.c%d.jpg" % (out.stem, i))
        try:
            subprocess.run(["ffmpeg", "-y", "-ss", "%.2f" % t, "-i", str(video), "-frames:v", "1",
                            "-vf", "scale=360:-2", "-q:v", "6", str(cand)], capture_output=True, timeout=180)
        except Exception:
            continue
        if not cand.exists() or cand.stat().st_size == 0:
            continue
        mean, bright = frame_stats(cand)
        if best is None or mean > best[0]:
            best = (mean, cand)
        if mean >= 78:
            break
    if not best:
        return None
    best[1].replace(out)
    for c in out.parent.glob("%s.c*.jpg" % out.stem):
        try:
            c.unlink()
        except Exception:
            pass
    return out


def download(url, workdir, max_mb=400, item_seconds=300, fmt="b[width<=720]/hd/sd/bv*[width<=720]+ba/b"):
    """Direct media URL or a Facebook page URL; returns (video_path, meta)."""
    if is_direct(url):
        dest = workdir / "direct.mp4"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=max(120, min(item_seconds, 600))) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
        return dest, {}
    out_tmpl = str(workdir / "%(id)s.%(ext)s")
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-playlist", "--socket-timeout", "25",
           "--retries", "3", "-f", fmt,
           "--max-filesize", "%dM" % max_mb, "--merge-output-format", "mp4",
           "--print-json", "-o", out_tmpl, url]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=item_seconds)
    meta = {}
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                meta = json.loads(line)
            except Exception:
                pass
    if p.returncode != 0 or not meta:
        raise RuntimeError((p.stderr or "yt-dlp failed")[-300:].replace("\n", " "))
    files = sorted(workdir.glob("*.mp4"), key=lambda f: f.stat().st_size, reverse=True)
    if not files:
        raise RuntimeError("no file produced")
    return files[0], meta


def release_for(tag):
    try:
        return gh("/repos/%s/releases/tags/%s" % (REPO, tag))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def rebuild_index():
    """data.json from every release that has a video asset."""
    releases, page = [], 1
    while True:
        chunk = gh("/repos/%s/releases?per_page=100&page=%d" % (REPO, page))
        if not chunk:
            break
        releases += chunk
        if len(chunk) < 100:
            break
        page += 1
    reels = []
    for r in releases:
        try:
            meta = json.loads(r.get("body") or "{}")
        except Exception:
            meta = {}
        assets = {a["name"].rsplit(".", 1)[-1]: a for a in r.get("assets", [])}
        mp4, jpg = assets.get("mp4"), assets.get("jpg")
        if not mp4:
            continue
        cat = meta.get("category") or ""
        reels.append({
            "id": meta.get("jid") or r["tag_name"].replace("reel-", ""),
            "rid": str(meta.get("rid") or ""),
            "title": meta.get("title") or "",
            "author": meta.get("author") or "",
            "dur": meta.get("duration") or 0,
            "cat": "متنوّع" if cat in ("", "عطور") else cat,
            "lang": meta.get("language") or "",
            "src": meta.get("source") or "",
            "bytes": mp4["size"],
            "created": int(meta.get("created") or 0),
            "video": mp4["browser_download_url"],
            "poster": jpg["browser_download_url"] if jpg else "",
        })
    reels.sort(key=lambda x: -x["created"])
    save_json(DATA, {"reels": reels})
    log("index rebuilt with %d reels" % len(reels))
    return len(reels)


def kind_of(value):
    """'episodes' for a long-form batch, 'reels' for anything else."""
    return "episodes" if str(value or "").strip().lower() in EPISODE_WORDS else "reels"


def item_kind(item, batch_kind):
    return kind_of(item.get("kind") or item.get("type") or batch_kind)


def select_todo(items, now, batch_kind=None):
    """Items this run may start, each with its kind, capped per kind."""
    picked, counts = [], {"reels": 0, "episodes": 0}
    for it in items:
        if it.get("state") == "done":
            continue
        if RETRY_ONLY:
            if not it.get("attempts"):
                continue
            if now - (it.get("last_attempt") or 0) < RETRY_AFTER_MIN * 60:
                continue
        if (it.get("attempts") or 0) >= MAX_ATTEMPTS:
            continue
        kind = item_kind(it, batch_kind)
        if counts[kind] >= PROFILES[kind]["per_run"]:
            continue
        counts[kind] += 1
        picked.append((it, kind))
    return picked


def main():
    queue = load_json(QUEUE, {"items": []})
    status = load_json(STATUS, {"items": {}, "last_run": 0})
    items = queue.get("items", [])
    now = time.time()
    # Stamped before any work so the failure-report step can tell this run's failures from
    # older ones. last_run is only written at the end of the run, which is too late for it.
    status["run_started"] = int(now)
    todo = select_todo(items, now, queue.get("kind") or queue.get("batch"))
    run_seconds = max([PROFILES[k]["run_seconds"] for _, k in todo] or [PROFILES["reels"]["run_seconds"]])
    kinds = {}
    for _, k in todo:
        kinds[k] = kinds.get(k, 0) + 1
    log("queue %d, to fetch %d %s (retry-only=%s, run budget %d min)"
        % (len(items), len(todo), kinds, RETRY_ONLY, run_seconds // 60))
    run_started = time.time()
    failures = 0
    completed = []
    for it, kind in todo:
        profile = PROFILES[kind]
        if time.time() - run_started > run_seconds:
            log("stopping early after %d minutes; the rest stay queued for the next run"
                % int((time.time() - run_started) / 60))
            break
        url = it.get("url", "")
        rid = reel_id(url) or it.get("rid") or ""
        tag = "reel-" + (rid or str(int(now)))
        it["attempts"] = (it.get("attempts") or 0) + 1
        it["last_attempt"] = int(now)
        started = time.time()
        try:
            if release_for(tag):
                log("already stored: %s" % tag)
                it["state"] = "done"
                it["result"] = "already stored"
                status["items"][rid or url] = {"ok": True, "note": "already stored", "at": int(now)}
                completed.append(rid or url)
                continue
            work = Path("work") / (rid or str(int(now)))
            work.mkdir(parents=True, exist_ok=True)
            video, meta = download(url, work, profile["max_mb"], profile["item_seconds"], profile["format"])
            poster = make_poster(video, work / "poster.jpg")
            meta = {
                "title": meta.get("title") or it.get("title") or "",
                "author": meta.get("uploader") or meta.get("channel") or it.get("author") or "",
                "duration": meta.get("duration") or 0,
                "category": it.get("category") or "",
                "language": it.get("language") or "",
                "source": it.get("source") or "link",
                "rid": rid,
                "jid": rid,
                "url": url,
                "created": int(started),
            }
            rel = gh("/repos/%s/releases" % REPO, "POST", {
                "tag_name": tag, "name": tag, "body": json.dumps(meta, ensure_ascii=False),
                "draft": False, "prerelease": False,
            })
            upload_asset(rel["id"], "%s.mp4" % (rid or tag), video, "video/mp4")
            if poster:
                upload_asset(rel["id"], "%s.jpg" % (rid or tag), poster, "image/jpeg")
            it["state"] = "done"
            it["result"] = "stored"
            completed.append(rid or url)
            status["items"][rid or url] = {"ok": True, "title": meta["title"][:120],
                                           "seconds": round(time.time() - started, 1), "at": int(now)}
            log("stored %s (%.1fs)" % (tag, time.time() - started))
        except Exception as e:
            failures += 1
            msg = str(e)[:300]
            status["items"][rid or url] = {"ok": False, "error": msg, "at": int(now),
                                           "attempts": it.get("attempts")}
            log("FAILED %s: %s" % (url, msg))
        finally:
            try:
                subprocess.run(["rm", "-rf", "work"], check=False)
            except Exception:
                pass
    queue["items"] = [i for i in items if i.get("state") != "done"]
    status["last_run"] = int(now)
    status["failures"] = failures
    status["completed"] = completed
    save_json(QUEUE, queue)
    save_json(STATUS, status)
    rebuild_index()
    if failures:
        log("%d item(s) failed" % failures)
        sys.exit(1)


if __name__ == "__main__":
    main()
