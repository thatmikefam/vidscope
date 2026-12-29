#!/usr/bin/env python3
"""
vidscope desktop app: local server.

Serves the app on 127.0.0.1 only. Every data request needs the random token made
at launch (only the window launch.sh opens gets it); every request that changes
something is a POST from the page's own Origin with that token. Same model as
thatmikefam Studio's app/server.mjs.

Runs analyses with vidscope.py (one at a time, queued), shows the library of
everything in ~/vidscope, and runs Claude chats about one or more videos through
`claude -p` on your subscription login (never an API key).
"""
from __future__ import annotations

import csv
import datetime as dt
import http.server
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
PUBLIC = HERE / "public"
PORT = int(os.environ.get("VIDSCOPE_APP_PORT", "8765"))
OUT = Path(os.environ.get("VIDSCOPE_OUT", Path.home() / "vidscope")).expanduser().resolve()
APP_HOME = Path(os.environ.get("VIDSCOPE_HOME", Path.home() / ".vidscope")).expanduser()
SESSION_DIR = APP_HOME / "app"
VIDSCOPE_PY = next((p for p in (APP_HOME / "vidscope.py", HERE.parent / "vidscope.py") if p.exists()),
                   HERE.parent / "vidscope.py")
CHATS = OUT / "_chats"
JOBS_DIR = OUT / "_jobs"
INBOX = OUT / "_inbox"
CONTEXT_FILE = OUT / "_context.md"
USAGE_LOG = OUT / "usage.csv"
COOKIE_DIR = APP_HOME / "cookies"
COOKIE_RULES = {  # platform: (domain it must contain, cookie names that prove a login: any of these)
    "instagram": ("instagram.com", {"sessionid"}),
    "facebook": ("facebook.com", {"c_user"}),
    "tiktok": ("tiktok.com", {"sessionid", "sessionid_ss"}),
    "youtube": ("youtube.com", {"SID", "__Secure-3PSID", "LOGIN_INFO"}),
}
TOKEN = secrets.token_urlsafe(32)
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,200}$")
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
MAX_UPLOAD = 4 * 1024 ** 3

for d in (OUT, CHATS, JOBS_DIR, INBOX, SESSION_DIR):
    d.mkdir(parents=True, exist_ok=True)


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def write_json(p: Path, data) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    tmp.replace(p)


def inside(base: Path, p: Path) -> bool:
    try:
        p.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def video_dir(vid: str) -> Path | None:
    if not ID_RE.match(vid or "") or vid.startswith("_"):
        return None
    d = OUT / vid
    return d if d.is_dir() and (d / "data.json").exists() else None


def log_usage(kind: str, model: str, cost: float, note: str, source: str) -> None:
    new = not USAGE_LOG.exists()
    with USAGE_LOG.open("a") as fh:
        if new:
            fh.write("date,mode,model,cost_usd_est,input_tokens,cache_read_tokens,cache_write_tokens,"
                     "output_tokens,turns,seconds,note,source\n")
        fh.write(",".join([dt.datetime.now().strftime("%Y-%m-%d %H:%M"), kind, model, f"{cost:.4f}",
                           "", "", "", "", "", "", note.replace(",", " "),
                           '"' + source.replace('"', "") + '"']) + "\n")


# --------------------------------------------------------------------------- #
# library
# --------------------------------------------------------------------------- #
def summarize(d: Path) -> dict:
    data = read_json(d / "data.json", {}) or {}
    meta, specs = data.get("meta", {}), data.get("specs", {})
    reports = sorted(p.stem.replace("report-", "") for p in d.glob("report-*.md"))
    title = meta.get("title") or d.name
    if re.match(r"^(video|reel|post) by ", title, re.I):
        title = (meta.get("description_caption") or "").strip().split("\n")[0][:120] or title
    return {
        "id": d.name, "title": title, "creator": meta.get("creator"),
        "handle": meta.get("creator_handle"), "platform": meta.get("platform"),
        "posted": meta.get("upload_date"), "duration": specs.get("duration_s"),
        "views": meta.get("views"), "likes": meta.get("likes"), "comments": meta.get("comments"),
        "url": meta.get("source_url"), "reports": reports,
        "thumb": "thumbnail.jpg" if (d / "thumbnail.jpg").exists() else
                 ("contact_sheet.jpg" if (d / "contact_sheet.jpg").exists() else None),
        "analyzed": dt.datetime.fromtimestamp(d.stat().st_mtime).isoformat(timespec="seconds"),
    }


def library() -> list[dict]:
    out = []
    for d in OUT.iterdir():
        if d.is_dir() and not d.name.startswith(("_", ".")) and (d / "data.json").exists():
            try:
                out.append(summarize(d))
            except Exception:
                pass
    out.sort(key=lambda x: x["analyzed"], reverse=True)
    return out


def video_detail(d: Path) -> dict:
    data = read_json(d / "data.json", {}) or {}
    reports = {p.stem.replace("report-", ""): p.read_text(errors="replace") for p in sorted(d.glob("report-*.md"))}
    frames = {}
    for fj in d.glob("frames_*.json"):
        frames[fj.stem.replace("frames_", "")] = read_json(fj, [])
    tr = read_json(d / "transcript.json")
    video = next((p.name for p in d.glob("video.*") if p.suffix.lower() in VIDEO_EXT), None)
    return {"summary": summarize(d), "data": data, "reports": reports, "frames": frames,
            "transcript": tr.get("segments") if tr else None,
            "transcript_engine": tr.get("engine") if tr else None,
            "video": video, "contact_sheet": (d / "contact_sheet.jpg").exists()}


# --------------------------------------------------------------------------- #
# analysis jobs (one at a time)
# --------------------------------------------------------------------------- #
STAGES = ["download", "scan", "frames", "claude", "gaps", "done"]
jobs: dict[str, dict] = {}
job_order: list[str] = []
job_lock = threading.Lock()
job_cv = threading.Condition(job_lock)
procs: dict[str, subprocess.Popen] = {}


def save_jobs() -> None:
    keep = job_order[-60:]
    write_json(JOBS_DIR / "jobs.json", [jobs[j] for j in keep if j in jobs])


def load_jobs() -> None:
    for j in read_json(JOBS_DIR / "jobs.json", []) or []:
        if j.get("state") in ("queued", "running"):
            j["state"] = "stopped"
            j["error"] = "the app closed while this was running"
        jobs[j["id"]] = j
        job_order.append(j["id"])


def public_job(j: dict) -> dict:
    return {k: v for k, v in j.items() if k != "_raw"}


def new_job(source: str, mode: str, focus: str | None, fresh: bool) -> dict:
    jid = uuid.uuid4().hex[:10]
    j = {"id": jid, "source": source, "mode": mode, "focus": focus or "", "fresh": fresh,
         "state": "queued", "stage": None, "label": "Waiting in line", "log": [], "folder": None,
         "reports": [], "cost": 0.0, "error": None, "created": now(), "started": None, "finished": None}
    with job_cv:
        jobs[jid] = j
        job_order.append(jid)
        save_jobs()
        job_cv.notify_all()
    return j


def run_job(j: dict) -> None:
    cmd = [sys.executable, str(VIDSCOPE_PY), j["source"], "--mode", j["mode"]]
    if j["focus"]:
        cmd += ["--focus", j["focus"]]
    if j["fresh"]:
        cmd += ["--fresh"]
    env = dict(os.environ, VIDSCOPE_EVENTS="1", PYTHONUNBUFFERED="1", VIDSCOPE_OUT=str(OUT))
    env.pop("ANTHROPIC_API_KEY", None)  # analyses run on the subscription login
    errlog = (JOBS_DIR / f"{j['id']}.log").open("w")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errlog, text=True, errors="replace",
                         env=env, start_new_session=True, cwd=str(OUT))
    procs[j["id"]] = p
    for line in p.stdout:
        line = line.rstrip("\n")
        if not line.startswith("@@EV "):
            continue
        try:
            e = json.loads(line[5:])
        except json.JSONDecodeError:
            continue
        with job_lock:
            t = e.get("type")
            if t == "log":
                j["log"] = (j["log"] + [{"kind": e.get("kind"), "msg": e.get("msg"), "at": now()}])[-200:]
            elif t == "stage":
                j["stage"], j["label"] = e.get("stage"), e.get("label")
            elif t == "folder":
                j["folder"] = Path(e["path"]).name
            elif t == "report":
                j["folder"] = Path(e["folder"]).name
                if e.get("mode") not in j["reports"]:
                    j["reports"].append(e.get("mode"))
            elif t == "cost":
                j["cost"] = round(j["cost"] + float(e.get("usd") or 0), 4)
            elif t == "error":
                j["error"] = e.get("msg")
            elif t == "done":
                j["stage"], j["label"] = "done", "Done"
    rc = p.wait()
    errlog.close()
    procs.pop(j["id"], None)
    with job_lock:
        j["finished"] = now()
        if j["state"] == "cancelling":
            j["state"], j["label"] = "stopped", "Stopped"
        elif rc == 0 and not j["error"]:
            j["state"], j["stage"], j["label"] = "done", "done", "Done"
        else:
            j["state"] = "failed"
            if not j["error"]:
                tail = (JOBS_DIR / f"{j['id']}.log").read_text(errors="replace")[-1200:]
                j["error"] = tail.strip() or f"vidscope exited with code {rc}"
            j["label"] = "Failed"
        save_jobs()


def worker() -> None:
    while True:
        with job_cv:
            nxt = None
            while nxt is None:
                nxt = next((jobs[i] for i in job_order if jobs[i]["state"] == "queued"), None)
                if nxt is None:
                    job_cv.wait()
            nxt["state"], nxt["started"], nxt["label"] = "running", now(), "Starting"
            save_jobs()
        try:
            run_job(nxt)
        except Exception as e:
            with job_lock:
                nxt["state"], nxt["error"], nxt["label"] = "failed", str(e), "Failed"
                save_jobs()


def cancel_job(jid: str) -> bool:
    with job_lock:
        j = jobs.get(jid)
        if not j:
            return False
        if j["state"] == "queued":
            j["state"], j["label"] = "stopped", "Removed from the line"
            save_jobs()
            return True
        if j["state"] != "running":
            return False
        j["state"], j["label"] = "cancelling", "Stopping"
    p = procs.get(jid)
    if p:
        try:
            os.killpg(p.pid, signal.SIGINT)
            threading.Timer(4.0, lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL)).start()
        except ProcessLookupError:
            pass
    return True


# --------------------------------------------------------------------------- #
# chats
# --------------------------------------------------------------------------- #
chat_live: dict[str, dict] = {}   # cid -> {"running", "partial", "status", "error"}
chat_lock = threading.Lock()

CHAT_RULES = """You are the user's content research and writing partner inside vidscope, a private tool that
tears down short-form and YouTube videos. You run on their machine. The working folder holds one
folder per analyzed video.

HOW TO WORK
- The videos in this chat are listed below with their files. Read a video's report before you
  answer anything about it (once per conversation; it stays in your context after that).
- For exact wording, read transcript.txt. Open frame images only when the question is visual.
- Files the user attaches are listed in their message with their paths. Read them.
- Ground what you say about a video in its report or transcript, with the video and a timestamp,
  like (the creator's reel, 0:03.6). If something isn't in the material, say so.
- When they ask you to write content (hooks, scripts, captions, outlines), use the patterns and
  practices from the videos, adapted to them. Follow USER CONTEXT below. Never copy a creator's
  lines word for word into their content; turn them into patterns.
- Be direct. Lead with the answer. No filler.
- Never use em dashes or en dashes. Use commas, colons, periods or parentheses. Straight quotes.
"""


def chat_dir(cid: str) -> Path | None:
    if not re.match(r"^[a-f0-9]{12}$", cid or ""):
        return None
    d = CHATS / cid
    return d if (d / "chat.json").exists() else None


def chat_list() -> list[dict]:
    out = []
    for d in CHATS.iterdir():
        c = read_json(d / "chat.json")
        if c:
            out.append({k: c.get(k) for k in ("id", "title", "videos", "updated", "kind", "cost")}
                       | {"messages": len(c.get("messages", []))})
    out.sort(key=lambda c: c.get("updated") or "", reverse=True)
    return out


def create_chat(videos: list[str], title: str | None, kind: str) -> dict:
    videos = [v for v in videos if video_dir(v)]
    cid = uuid.uuid4().hex[:12]
    d = CHATS / cid
    (d / "files").mkdir(parents=True)
    if not title:
        title = summarize(OUT / videos[0])["title"][:80] if len(videos) == 1 else f"{len(videos)} videos"
    c = {"id": cid, "title": title, "kind": kind, "videos": videos, "session_id": None, "cost": 0.0,
         "created": now(), "updated": now(), "messages": []}
    write_json(d / "chat.json", c)
    return c


def video_chat(vid: str) -> dict:
    for d in CHATS.iterdir():
        c = read_json(d / "chat.json")
        if c and c.get("kind") == "video" and c.get("videos") == [vid]:
            return c
    return create_chat([vid], None, "video")


def system_prompt(c: dict) -> str:
    parts = [CHAT_RULES, "\nVIDEOS IN THIS CHAT"]
    for vid in c["videos"]:
        d = video_dir(vid)
        if not d:
            continue
        s = summarize(d)
        files = [f"    report ({m}): {vid}/report-{m}.md" for m in s["reports"]]
        if (d / "transcript.txt").exists():
            files.append(f"    transcript: {vid}/transcript.txt")
        for fj in sorted(d.glob("frames_*.json")):
            files.append(f"    frames: {vid}/{fj.stem}/ (index: {vid}/{fj.name})")
        if (d / "contact_sheet.jpg").exists():
            files.append(f"    contact sheet: {vid}/contact_sheet.jpg")
        parts.append(f"- {s['title']} | {s.get('creator') or '?'} | {s.get('platform')} | "
                     f"{round(s.get('duration') or 0)}s\n" + "\n".join(files))
    ctx = CONTEXT_FILE.read_text(errors="replace").strip() if CONTEXT_FILE.exists() else ""
    parts.append("\nUSER CONTEXT (their voice, brand and rules for anything you write for them)\n"
                 + (ctx or "(empty: they haven't filled it in yet)"))
    return "\n".join(parts)


def run_chat(cid: str, text: str, files: list[str], web: bool, model: str, budget: float) -> None:
    d = CHATS / cid
    c = read_json(d / "chat.json")
    live = chat_live[cid]
    claude = shutil.which("claude")
    try:
        if not claude:
            raise RuntimeError("claude CLI not found on PATH. Rebuild the Dock app from a Terminal where `claude` works.")
        (d / "system.md").write_text(system_prompt(c))
        tools = "Read,Glob,Grep" + (",WebSearch,WebFetch" if web else "")
        cmd = [claude, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--model", model, "--tools", tools, "--allowedTools", tools,
               "--strict-mcp-config", "--disable-slash-commands",
               # with --resume the cap counts the whole conversation, so add what it has already spent
               "--max-budget-usd", f"{budget + (float(c.get('cost') or 0) if c.get('session_id') else 0):.2f}",
               "--system-prompt-file", str(d / "system.md")]
        if c.get("session_id"):
            cmd += ["--resume", c["session_id"]]
        msg = text
        if files:
            msg += "\n\nAttached files (read them):\n" + "\n".join(f"- _chats/{cid}/files/{f}" for f in files)
        env = dict(os.environ)
        env.pop("ANTHROPIC_API_KEY", None)
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, errors="replace", cwd=str(OUT), env=env, start_new_session=True)
        live["pid"] = p.pid
        p.stdin.write(msg)
        p.stdin.close()
        result = None
        for line in p.stdout:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = e.get("type")
            if t == "stream_event":
                ev = e.get("event") or {}
                delta = ev.get("delta") or {}
                if delta.get("type") == "text_delta":
                    with chat_lock:
                        live["partial"] += delta.get("text", "")
                        live["status"] = ""
                elif ev.get("type") == "message_start" and live["partial"] and not live["partial"].endswith("\n\n"):
                    with chat_lock:
                        live["partial"] += "\n\n"
            elif t == "assistant":
                for item in (e.get("message") or {}).get("content") or []:
                    if item.get("type") == "tool_use":
                        inp = item.get("input") or {}
                        what = inp.get("file_path") or inp.get("query") or inp.get("url") or inp.get("pattern") or ""
                        with chat_lock:
                            live["status"] = f"{item.get('name')}: {Path(what).name if item.get('name') == 'Read' else what}"
            elif t == "result":
                result = e
        p.wait()
        err = p.stderr.read()
        if not result:
            raise RuntimeError((err or "no answer from claude")[-800:])
        total = float(result.get("total_cost_usd") or 0)
        prior = float(c.get("cost") or 0) if c.get("session_id") else 0.0
        cost = max(0.0, total - prior)
        answer = (result.get("result") or live["partial"]).strip()
        answer = re.sub(r"\s*—\s*", ", ", answer)
        answer = re.sub(r"\s*–\s*", ", ", answer)
        c = read_json(d / "chat.json")
        c["session_id"] = result.get("session_id") or c.get("session_id")
        c["cost"] = round((c.get("cost") or 0) + cost, 4)
        c["messages"].append({"role": "assistant", "text": answer, "at": now(), "cost": round(cost, 4),
                              "error": result.get("subtype") if result.get("is_error") else None})
        c["updated"] = now()
        write_json(d / "chat.json", c)
        log_usage("chat", model, cost, f"chat {cid}", c["title"])
    except Exception as e:
        c = read_json(d / "chat.json")
        c["messages"].append({"role": "assistant", "text": "", "at": now(), "error": str(e)})
        c["updated"] = now()
        write_json(d / "chat.json", c)
    finally:
        with chat_lock:
            live.update(running=False, partial="", status="", pid=None)


def send_chat(cid: str, text: str, files: list[str], web: bool, model: str, budget: float) -> str | None:
    d = chat_dir(cid)
    if not d:
        return "no such chat"
    with chat_lock:
        live = chat_live.setdefault(cid, {"running": False, "partial": "", "status": "", "pid": None})
        if live["running"]:
            return "Claude is still answering the last message"
        live.update(running=True, partial="", status="Starting")
    files = [f for f in files if (d / "files" / f).is_file()]
    c = read_json(d / "chat.json")
    c["messages"].append({"role": "user", "text": text, "files": files, "at": now(), "web": web})
    c["updated"] = now()
    if len(c["messages"]) == 1 and c.get("kind") == "create":
        c["title"] = text.strip().split("\n")[0][:70] or c["title"]
    write_json(d / "chat.json", c)
    threading.Thread(target=run_chat, args=(cid, text, files, web, model, budget), daemon=True).start()
    return None


def stop_chat(cid: str) -> None:
    live = chat_live.get(cid)
    if live and live.get("pid"):
        try:
            os.killpg(live["pid"], signal.SIGINT)
        except ProcessLookupError:
            pass


# --------------------------------------------------------------------------- #
# usage summary
# --------------------------------------------------------------------------- #
def usage_summary() -> dict:
    rows = []
    if USAGE_LOG.exists():
        try:
            rows = list(csv.DictReader(USAGE_LOG.open()))
        except Exception:
            rows = []
    nowd = dt.datetime.now()
    out = {"month": 0.0, "year": 0.0, "all": 0.0, "count_year": 0}
    for r in rows:
        try:
            d = dt.datetime.strptime(r["date"], "%Y-%m-%d %H:%M")
            c = float(r.get("cost_usd_est") or 0)
        except Exception:
            continue
        out["all"] += c
        if d.year == nowd.year:
            out["year"] += c
            out["count_year"] += 1
        if (nowd - d).days < 30:
            out["month"] += c
    return {k: round(v, 2) if isinstance(v, float) else v for k, v in out.items()}


# --------------------------------------------------------------------------- #
# connections (logins for Instagram, Facebook, TikTok, YouTube)
# --------------------------------------------------------------------------- #
def run_vidscope_json(args: list[str], timeout: int) -> dict:
    env = dict(os.environ, VIDSCOPE_OUT=str(OUT))
    env.pop("ANTHROPIC_API_KEY", None)
    p = subprocess.run([sys.executable, str(VIDSCOPE_PY)] + args, capture_output=True, text=True,
                       errors="replace", timeout=timeout, env=env)
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        raise RuntimeError((p.stderr or p.stdout or "vidscope gave no answer")[-600:])


def connections_state() -> dict:
    try:
        b = run_vidscope_json(["--list-browsers"], 30)
    except Exception as e:
        b = {"browsers": [], "saved": "", "error": str(e)}
    status = read_json(COOKIE_DIR / "status.json", {}) or {}
    files = {}
    for plat in COOKIE_RULES:
        f = COOKIE_DIR / f"{plat}.txt"
        files[plat] = {
            "connected": f.is_file() and f.stat().st_size > 0,
            "added": dt.datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds") if f.is_file() else None,
            **{k: status.get(plat, {}).get(k) for k in ("last_ok", "via", "last_fail", "last_error")},
        }
    last_ig = next((j["source"] for j in reversed([jobs[i] for i in job_order if i in jobs])
                    if "instagram.com" in j.get("source", "")), "")
    return {"browsers": b.get("browsers", []), "saved": b.get("saved", ""), "browser_error": b.get("error"),
            "files": files, "last_instagram": last_ig}


def valid_browser_specs() -> set[str]:
    out = set()
    for br in run_vidscope_json(["--list-browsers"], 30).get("browsers", []):
        out.add(br["spec"])
        out.update(p["spec"] for p in br.get("profiles", []))
    return out


def save_cookie_file(plat: str, raw: bytes) -> dict:
    """Checks it's a real login export for that site (Netscape cookies.txt), then saves it
    readable by you only. Never logs or returns the contents."""
    domain, needed = COOKIE_RULES[plat]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("that isn't a cookies.txt file (it isn't plain text)")
    names, rows = set(), 0
    for line in text.splitlines():
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        rows += 1
        if domain in parts[0]:
            names.add(parts[5])
    if not rows:
        raise ValueError("that isn't a cookies.txt file. Export it with the extension's Export button (Netscape format)")
    if not names:
        raise ValueError(f"this file has no {domain} cookies. Export it while you're on {domain}")
    if not names & needed:
        raise ValueError(f"this file has {domain} cookies but no login in them. Log in at {domain} first, then export again")
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(COOKIE_DIR, 0o700)
    dest = COOKIE_DIR / f"{plat}.txt"
    tmp = COOKIE_DIR / f".{plat}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    tmp.replace(dest)
    os.chmod(dest, 0o600)
    return {"ok": True, "platform": plat}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
       "media-src 'self' blob:; connect-src 'self'; font-src 'self'; object-src 'none'; "
       "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "vidscope"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet
        pass

    # ---- helpers
    def host_ok(self) -> bool:
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def origin_ok(self) -> bool:
        return self.headers.get("Origin") in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")

    def token_ok(self, q: dict) -> bool:
        t = self.headers.get("X-Token") or (q.get("t") or [""])[0]
        return secrets.compare_digest(t or "", TOKEN)

    def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, data, code: int = 200) -> None:
        self.send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def fail(self, code: int, msg: str) -> None:
        self.json({"error": msg}, code)

    def body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    def save_upload(self, dest_dir: Path) -> str:
        name = unquote(self.headers.get("X-Filename") or "file")
        name = re.sub(r"[^A-Za-z0-9._ \-]+", "_", Path(name).name).strip() or "file"
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_UPLOAD:
            raise ValueError("file is empty or over 4 GB")
        dest = dest_dir / name
        i = 1
        while dest.exists():
            dest = dest_dir / f"{Path(name).stem}-{i}{Path(name).suffix}"
            i += 1
        left = n
        with dest.open("wb") as fh:
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                fh.write(chunk)
                left -= len(chunk)
        return dest.name

    def serve_file(self, p: Path) -> None:
        if not p.is_file():
            return self.fail(404, "not found")
        size = p.stat().st_size
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if p.suffix == ".md":
            ctype = "text/markdown; charset=utf-8"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, max-age=60")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with p.open("rb") as fh:
            fh.seek(start)
            left = length
            try:
                while left > 0:
                    chunk = fh.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # ---- GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self.host_ok():
            return self.fail(403, "bad host")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = unquote(u.path)
        if path == "/ping":
            return self.send(200, b"ok", "text/plain")
        if path in ("/", "/index.html"):
            return self.send(200, (PUBLIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if re.match(r"^/(app\.js|app\.css|icon\.svg|vendor/[a-z]+\.js)$", path):
            p = PUBLIC / path.lstrip("/")
            if p.is_file():
                ctype = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}[p.suffix]
                return self.send(200, p.read_bytes(), ctype + "; charset=utf-8")
            return self.fail(404, "not found")
        if not self.token_ok(q):
            return self.fail(401, "missing key: open the app from the Dock")

        if path == "/api/state":
            with job_lock:
                js = [public_job(jobs[i]) for i in job_order[-30:]][::-1]
            return self.json({"library": library(), "jobs": js, "chats": chat_list(),
                              "usage": usage_summary(), "out": str(OUT),
                              "context_set": CONTEXT_FILE.exists() and CONTEXT_FILE.stat().st_size > 0})
        m = re.match(r"^/api/video/([^/]+)$", path)
        if m:
            d = video_dir(m.group(1))
            return self.json(video_detail(d)) if d else self.fail(404, "no such video")
        m = re.match(r"^/api/video/([^/]+)/chat$", path)
        if m:
            if not video_dir(m.group(1)):
                return self.fail(404, "no such video")
            return self.json(video_chat(m.group(1)))
        m = re.match(r"^/api/chats/([^/]+)$", path)
        if m:
            d = chat_dir(m.group(1))
            if not d:
                return self.fail(404, "no such chat")
            c = read_json(d / "chat.json")
            with chat_lock:
                c["live"] = dict(chat_live.get(m.group(1)) or {"running": False, "partial": "", "status": ""})
                c["live"].pop("pid", None)
            return self.json(c)
        if path == "/api/context":
            return self.json({"text": CONTEXT_FILE.read_text(errors="replace") if CONTEXT_FILE.exists() else ""})
        if path == "/api/connections":
            return self.json(connections_state())
        m = re.match(r"^/files/([^/]+)/(.+)$", path)
        if m:
            d = video_dir(m.group(1))
            if not d:
                return self.fail(404, "no such video")
            p = (d / m.group(2))
            if not inside(d, p):
                return self.fail(403, "outside the video folder")
            return self.serve_file(p)
        m = re.match(r"^/chatfiles/([^/]+)/(.+)$", path)
        if m:
            d = chat_dir(m.group(1))
            p = d / "files" / m.group(2) if d else None
            if not d or not inside(d / "files", p):
                return self.fail(404, "not found")
            return self.serve_file(p)
        return self.fail(404, "not found")

    # ---- POST
    def do_POST(self):
        if not self.host_ok() or not self.origin_ok():
            return self.fail(403, "bad origin")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self.token_ok(q):
            return self.fail(401, "missing key")
        path = unquote(u.path)
        try:
            if path == "/api/upload-video":
                name = self.save_upload(INBOX)
                if Path(name).suffix.lower() not in VIDEO_EXT:
                    (INBOX / name).unlink(missing_ok=True)
                    return self.fail(400, "not a video file (mp4, mov, m4v, webm, mkv)")
                return self.json({"path": str(INBOX / name)})
            if path == "/api/connections/cookies":
                plat = (q.get("platform") or [""])[0]
                if plat not in COOKIE_RULES:
                    return self.fail(400, "unknown platform")
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > 2_000_000:
                    return self.fail(400, "that file is empty or too big for a cookies.txt")
                return self.json(save_cookie_file(plat, self.rfile.read(n)))
            m = re.match(r"^/api/chats/([^/]+)/upload$", path)
            if m:
                d = chat_dir(m.group(1))
                if not d:
                    return self.fail(404, "no such chat")
                return self.json({"name": self.save_upload(d / "files")})

            if (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
                return self.fail(415, "json only")
            b = self.body_json()

            if path == "/api/jobs":
                src = (b.get("source") or "").strip()
                mode = b.get("mode") if b.get("mode") in ("style", "info", "full", "both") else "full"
                if not src:
                    return self.fail(400, "paste a link")
                is_local = src.startswith("/") and inside(INBOX, Path(src))
                if not (re.match(r"^https?://\S+$", src) or is_local):
                    return self.fail(400, "that doesn't look like a link")
                j = new_job(src, mode, (b.get("focus") or "").strip()[:500], bool(b.get("fresh")))
                return self.json(public_job(j))
            m = re.match(r"^/api/jobs/([^/]+)/cancel$", path)
            if m:
                return self.json({"ok": cancel_job(m.group(1))})
            if path == "/api/context":
                CONTEXT_FILE.write_text(str(b.get("text") or "")[:200_000])
                return self.json({"ok": True})
            if path == "/api/connections/browser":
                spec = str(b.get("spec") or "")
                choice = APP_HOME / "cookie-browser"
                if not spec:
                    choice.unlink(missing_ok=True)
                elif spec in valid_browser_specs():
                    choice.parent.mkdir(parents=True, exist_ok=True)
                    choice.write_text(spec)
                else:
                    return self.fail(400, "that browser or profile isn't on this Mac")
                return self.json(connections_state())
            if path == "/api/connections/cookies-remove":
                plat = str(b.get("platform") or "")
                if plat not in COOKIE_RULES:
                    return self.fail(400, "unknown platform")
                (COOKIE_DIR / f"{plat}.txt").unlink(missing_ok=True)
                return self.json(connections_state())
            if path == "/api/connections/test":
                url = str(b.get("url") or "").strip()
                if not re.match(r"^https?://\S+$", url):
                    return self.fail(400, "paste a link to test with")
                args = ["--test-login", url]
                spec = str(b.get("spec") or "")
                if spec:
                    if spec not in valid_browser_specs():
                        return self.fail(400, "that browser or profile isn't on this Mac")
                    args += ["--browser", spec]
                try:
                    return self.json(run_vidscope_json(args, 240))
                except subprocess.TimeoutExpired:
                    return self.fail(504, "the test took over 4 minutes; try again")
                except RuntimeError as e:
                    return self.fail(500, str(e))
            if path == "/api/chats":
                vids = [v for v in b.get("videos") or [] if isinstance(v, str)]
                if not vids:
                    return self.fail(400, "pick at least one video")
                return self.json(create_chat(vids, (b.get("title") or "").strip()[:80] or None, "create"))
            m = re.match(r"^/api/chats/([^/]+)/(send|stop|videos|rename|delete)$", path)
            if m:
                cid, action = m.groups()
                d = chat_dir(cid)
                if not d:
                    return self.fail(404, "no such chat")
                if action == "send":
                    text = str(b.get("text") or "").strip()
                    if not text:
                        return self.fail(400, "empty message")
                    model = b.get("model") if b.get("model") in ("sonnet", "opus", "haiku") else "sonnet"
                    budget = min(max(float(b.get("budget") or 1.0), 0.1), 5.0)
                    err = send_chat(cid, text[:100_000], [str(f) for f in b.get("files") or []],
                                    bool(b.get("web")), model, budget)
                    return self.fail(409, err) if err else self.json({"ok": True})
                if action == "stop":
                    stop_chat(cid)
                    return self.json({"ok": True})
                c = read_json(d / "chat.json")
                if action == "videos":
                    vids = [v for v in b.get("videos") or [] if video_dir(v)]
                    if not vids:
                        return self.fail(400, "pick at least one video")
                    c["videos"] = vids
                elif action == "rename":
                    c["title"] = str(b.get("title") or c["title"])[:80]
                elif action == "delete":
                    shutil.move(str(d), str(Path.home() / ".Trash" / f"vidscope-chat-{cid}"))
                    return self.json({"ok": True})
                c["updated"] = now()
                write_json(d / "chat.json", c)
                return self.json(c)
            m = re.match(r"^/api/video/([^/]+)/trash$", path)
            if m:
                d = video_dir(m.group(1))
                if not d:
                    return self.fail(404, "no such video")
                dest = Path.home() / ".Trash" / d.name
                if dest.exists():
                    dest = dest.with_name(f"{d.name}-{int(time.time())}")
                shutil.move(str(d), str(dest))
                return self.json({"ok": True})
            return self.fail(404, "not found")
        except (ValueError, json.JSONDecodeError) as e:
            return self.fail(400, str(e))


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # the window closing or the video player seeking drops connections: not an error
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main() -> None:
    load_jobs()
    threading.Thread(target=worker, daemon=True).start()
    srv = Server(("127.0.0.1", PORT), Handler)
    session = SESSION_DIR / f"session-{PORT}.json"
    session.write_text(json.dumps({"pid": os.getpid(), "token": TOKEN, "port": PORT, "out": str(OUT)}))
    os.chmod(session, 0o600)

    def stop(*_):
        for p in list(procs.values()):
            try:
                os.killpg(p.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    print(f"vidscope app on http://127.0.0.1:{PORT} (out: {OUT})", flush=True)
    try:
        srv.serve_forever()
    finally:
        session.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
