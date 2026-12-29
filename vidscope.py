#!/usr/bin/env python3
"""
vidscope: private video teardown tool.

Give it a TikTok / Instagram Reel / Facebook Reel / YouTube Short / YouTube video
link (or a local video file) and it produces a full teardown folder:

  video.mp4, metadata.json, transcript (txt/srt/json), cut + transition list,
  hook frames, cut-boundary frames, contact sheet, audio stats, engagement math,
  and report.md (written by Claude Code headless: visual read of every frame,
  on-screen text, transitions, structure, tools mentioned with verified links,
  claims check, comments, why it worked, and a reusable format template).

Pipeline:
  1. yt-dlp       download video + caption/title/description/tags/comments/subs
  2. ffprobe      technical specs
  3. ffmpeg       per-frame scene scores -> hard cuts + gradual transition
                  candidates, black frames (fades), freeze frames
  4. ffmpeg       audio: loudness (LUFS), silences / dead air
  5. ffmpeg       hook frames (0-3s), before/after frame per cut, coverage frames,
                  contact sheet
  6. Whisper      local transcript with word timestamps (mlx-whisper on Apple
                  Silicon, faster-whisper elsewhere, platform subtitles fallback)
  7. Python       pacing, WPM, filler words, engagement ratios (deterministic math)
  8. claude -p    reads context + frames, web-verifies tools, writes report.md

Usage:
  vidscope <url-or-file> [<url-or-file> ...] [options]
  vidscope --help
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import textwrap
import time
from pathlib import Path

VERSION = "1.4.0"
HOME_OUT = Path(os.environ.get("VIDSCOPE_OUT", Path.home() / "vidscope"))
DEFAULT_BROWSER = os.environ.get("VIDSCOPE_BROWSER")  # None: find the browser with your login
IS_APPLE_SILICON = sys.platform == "darwin" and platform.machine() == "arm64"

FILLERS = ["um", "uh", "erm", "like", "you know", "basically", "literally",
           "actually", "kind of", "sort of", "i mean", "right", "so yeah"]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class C:
    B = "\033[1m"; D = "\033[2m"; G = "\033[32m"; Y = "\033[33m"; R = "\033[31m"; X = "\033[0m"


EVENTS = os.environ.get("VIDSCOPE_EVENTS") == "1"
JSON_MODE = False  # --list-browsers / --test-login print JSON on stdout; logs go to stderr


def ev(type_: str, **kw) -> None:
    """Machine-readable progress for the desktop app (VIDSCOPE_EVENTS=1)."""
    if EVENTS:
        print("@@EV " + json.dumps({"type": type_, **kw}, ensure_ascii=False), flush=True)


def log(msg: str, kind: str = "step") -> None:
    color = {"step": C.B, "ok": C.G, "warn": C.Y, "err": C.R, "dim": C.D}.get(kind, "")
    prefix = {"step": "==>", "ok": " ok", "warn": " !!", "err": "ERR", "dim": "   "}.get(kind, "   ")
    if EVENTS:
        ev("log", kind=kind, msg=msg)
        return
    print(f"{color}{prefix} {msg}{C.X}", flush=True, file=sys.stderr if JSON_MODE else sys.stdout)


def run(cmd: list[str], cwd: Path | None = None, check: bool = True,
        capture: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, cwd=cwd, text=True, capture_output=capture,
                       timeout=timeout, errors="replace")
    if check and p.returncode != 0:
        tail = (p.stderr or p.stdout or "")[-2500:]
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd[:4])} ...\n{tail}")
    return p


def ts(sec: float | None) -> str:
    """seconds -> M:SS.s (or H:MM:SS for long)."""
    if sec is None:
        return "?"
    sec = max(0.0, float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h >= 1:
        return f"{int(h)}:{int(m):02d}:{s:04.1f}"
    return f"{int(m)}:{s:04.1f}"


def srt_ts(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def slug(text: str, n: int = 40) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:n].rstrip("-")) or "video"


def pct(a, b) -> float | None:
    try:
        return round(100.0 * float(a) / float(b), 3) if a is not None and b else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def detect_platform(src: str) -> str:
    s = src.lower()
    if "tiktok.com" in s:
        return "tiktok"
    if "instagram.com" in s:
        return "instagram"
    if "facebook.com" in s or "fb.watch" in s:
        return "facebook"
    if "youtube.com/shorts" in s:
        return "youtube_short"
    if "youtube.com" in s or "youtu.be" in s:
        return "youtube"
    if re.match(r"^https?://", s):
        return "web"
    return "local"


def need(binary: str, hint: str) -> str:
    p = shutil.which(binary)
    if not p:
        log(f"missing '{binary}'. {hint}", "err")
        sys.exit(1)
    return p


# --------------------------------------------------------------------------- #
# 1. download
# --------------------------------------------------------------------------- #
def ytdlp_cmd() -> list[str]:
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return [need("yt-dlp", "Run install.sh or: brew install yt-dlp")]


# --------------------------------------------------------------------------- #
# login cookies: Instagram and Facebook usually need you logged in. Two ways in:
#   1. a login file you drop in the app's Connections screen (~/.vidscope/cookies/<platform>.txt)
#   2. a browser on this Mac that holds your login (picked in Connections, or found automatically)
# --------------------------------------------------------------------------- #
APP_SUPPORT = Path.home() / "Library" / "Application Support"
VS_HOME = Path(os.environ.get("VIDSCOPE_HOME", Path.home() / ".vidscope"))
COOKIE_CHOICE = VS_HOME / "cookie-browser"
COOKIE_DIR = VS_HOME / "cookies"
COOKIE_STATUS = COOKIE_DIR / "status.json"
CHROMIUM = [  # (yt-dlp name, label, user data folder)
    ("chrome", "Chrome", APP_SUPPORT / "Google" / "Chrome"),
    ("brave", "Brave", APP_SUPPORT / "BraveSoftware" / "Brave-Browser"),
    ("edge", "Edge", APP_SUPPORT / "Microsoft Edge"),
    ("vivaldi", "Vivaldi", APP_SUPPORT / "Vivaldi"),
    ("chromium", "Chromium", APP_SUPPORT / "Chromium"),
]
OTHER_BROWSERS = [
    ("safari", "Safari", Path.home() / "Library" / "Containers" / "com.apple.Safari"),
    ("firefox", "Firefox", APP_SUPPORT / "Firefox"),
    ("opera", "Opera", APP_SUPPORT / "com.operasoftware.Opera"),
    (f"chrome:{APP_SUPPORT / 'Arc' / 'User Data' / 'Default'}", "Arc", APP_SUPPORT / "Arc" / "User Data" / "Default"),
]
COOKIE_PLATFORM = {"instagram": "instagram", "facebook": "facebook", "tiktok": "tiktok",
                   "youtube": "youtube", "youtube_short": "youtube"}
_ytdlp_updated = False


def platform_key(plat: str) -> str | None:
    return COOKIE_PLATFORM.get(plat)


def cookie_file_for(plat: str) -> Path | None:
    key = platform_key(plat)
    p = COOKIE_DIR / f"{key}.txt" if key else None
    return p if p and p.is_file() and p.stat().st_size > 0 else None


def browser_label(spec: str | None) -> str:
    if not spec:
        return "no login"
    if spec.startswith("file:"):
        return "your login file"
    if "/Arc/" in spec:
        return "Arc"
    name, _, profile = spec.partition(":")
    label = {"chrome": "Chrome", "safari": "Safari", "brave": "Brave", "edge": "Edge", "firefox": "Firefox",
             "vivaldi": "Vivaldi", "opera": "Opera", "chromium": "Chromium"}.get(name, name.capitalize())
    return f"{label} ({profile})" if profile else label


def cookie_args(spec: str | None) -> list[str]:
    if not spec:
        return []
    if spec.startswith("file:"):
        return ["--cookies", spec[5:]]
    return ["--cookies-from-browser", spec]


def chromium_profiles(folder: Path) -> list[tuple[str, str, str]]:
    """(profile folder, profile name, state) for a Chromium-family browser."""
    out = []
    try:
        entries = sorted(folder.iterdir())
    except PermissionError:
        return [("", "", "blocked by macOS")]
    except OSError:
        return []
    for d in entries:
        if not (d.name == "Default" or re.match(r"^Profile \d+$", d.name)):
            continue
        name = d.name
        try:
            name = json.loads((d / "Preferences").read_text(errors="replace")).get("profile", {}).get("name") or d.name
        except Exception:
            pass
        cookie = next((c for c in (d / "Network" / "Cookies", d / "Cookies") if c.exists()), None)
        if cookie is None:
            state = "no login data"
        elif os.access(cookie, os.R_OK):
            state = "login data found"
        else:
            state = "blocked by macOS"
        out.append((d.name, name, state))
    return out


def list_browsers() -> list[dict]:
    """What the Connections screen shows: every browser on this Mac, its profiles, and whether
    vidscope can read its logins."""
    out = []
    for key, label, folder in CHROMIUM:
        if not folder.exists():
            continue
        profs = chromium_profiles(folder)
        out.append({"label": label, "spec": key, "folder": str(folder).replace(str(Path.home()), "~"),
                    "profiles": [{"spec": f"{key}:{d}", "name": n, "state": s} for d, n, s in profs if d],
                    "state": profs[0][2] if profs and not profs[0][0] else
                             ("profiles found" if profs else "no profiles found")})
    for spec, label, folder in OTHER_BROWSERS:
        if not folder.exists():
            continue
        state = "installed"
        if label == "Safari":
            cookie = folder / "Data" / "Library" / "Cookies" / "Cookies.binarycookies"
            try:
                with open(cookie, "rb"):
                    state = "login data found"
            except PermissionError:
                state = "blocked by macOS (needs Full Disk Access)"
            except OSError:
                state = "no login data"
        out.append({"label": label, "spec": spec, "folder": str(folder).replace(str(Path.home()), "~"),
                    "profiles": [], "state": state})
    return out


def saved_browser() -> str:
    try:
        return COOKIE_CHOICE.read_text().strip()
    except OSError:
        return ""


def cookie_candidates(preferred: str | None, plat: str = "") -> list[str | None]:
    """Your login file first, then no login, then your chosen browser, then every browser found."""
    out: list[str | None] = []
    f = cookie_file_for(plat)
    if f:
        out.append(f"file:{f}")
    out.append(None)
    for spec in (preferred, saved_browser()):
        if spec and spec not in out:
            out.append(spec)
    for key, _, folder in CHROMIUM:
        if key not in out and folder.exists():
            out.append(key)
    for spec, _, folder in OTHER_BROWSERS:
        if spec not in out and folder.exists():
            out.append(spec)
    return out


def remember_browser(spec: str | None) -> None:
    if spec and not spec.startswith("file:"):
        try:
            COOKIE_CHOICE.parent.mkdir(parents=True, exist_ok=True)
            COOKIE_CHOICE.write_text(spec)
        except OSError:
            pass


def record_status(plat: str, ok: bool, spec: str | None, err: str = "") -> None:
    """Last result per platform, for the Connections screen. Never stores cookies."""
    key = platform_key(plat)
    if not key:
        return
    try:
        COOKIE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(COOKIE_DIR, 0o700)
        st = json.loads(COOKIE_STATUS.read_text()) if COOKIE_STATUS.exists() else {}
        cur = st.get(key, {})
        now = dt.datetime.now().isoformat(timespec="seconds")
        if ok:
            cur.update(last_ok=now, via=browser_label(spec), last_error=None)
        else:
            cur.update(last_fail=now, last_error=err[:600])
        st[key] = cur
        COOKIE_STATUS.write_text(json.dumps(st, indent=1))
    except Exception:
        pass


def short_error(text: str) -> str:
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    errs = [l for l in lines if l.startswith("ERROR")]
    return (errs[-1] if errs else (lines[-1] if lines else "no output"))[:300]


def update_ytdlp_once() -> bool:
    """Instagram and TikTok change their sites often; a stale yt-dlp is the usual cause."""
    global _ytdlp_updated
    if _ytdlp_updated:
        return False
    _ytdlp_updated = True
    log("download failed: updating yt-dlp and trying once more", "warn")
    p = subprocess.run([sys.executable, "-m", "pip", "install", "-U", "--quiet", "yt-dlp[default,curl-cffi]"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        subprocess.run([sys.executable, "-m", "pip", "install", "-U", "--quiet", "yt-dlp[default]"],
                       capture_output=True, text=True)
    return True


def login_hint(plat: str, tried: list[str]) -> str:
    hint = ""
    if plat in ("instagram", "facebook", "tiktok"):
        hint += (f"\n    {plat.capitalize()} needs a login. In the vidscope app open Connections and drop in "
                 f"your {plat.capitalize()} login file (2 minutes, steps are on that screen), then Try again.")
    if any("blocked by macOS" in t or "Operation not permitted" in t for t in tried):
        hint += "\n    macOS blocked reading a browser's logins; the login file in Connections avoids that."
    return hint


def probe_login(src: str, plat: str, browser: str | None, use_cookies: bool = True) -> tuple[dict | None, str | None, list[str]]:
    """Metadata only (no download). Returns (info, the login that worked, what failed)."""
    tried = []
    for spec in (cookie_candidates(browser, plat) if use_cookies else [None]):
        cmd = ytdlp_cmd() + ["--no-playlist", "--no-warnings", "--skip-download", "--dump-single-json"]
        p = subprocess.run(cmd + cookie_args(spec) + [src], text=True, capture_output=True, errors="replace")
        if p.returncode == 0 and p.stdout.strip():
            try:
                return json.loads(p.stdout), spec, tried
            except json.JSONDecodeError:
                pass
        tried.append(f"{browser_label(spec)}: {short_error(p.stderr or p.stdout)}")
    return None, None, tried


def precheck(src: str, browser: str | None, use_cookies: bool = True, plat: str = "") -> dict:
    """Duration + title before downloading, so a 3-hour video gets stopped before it costs disk.
    Also finds which login works, so the download goes straight to it."""
    d, spec, _ = probe_login(src, plat, browser, use_cookies)
    if not d:
        return {}
    if spec:
        log(f"using {browser_label(spec)}", "dim")
        remember_browser(spec)
    return {"duration": d.get("duration"), "title": d.get("title"), "cookies": spec,
            "has_subs": bool(d.get("subtitles") or d.get("automatic_captions"))}


def test_login(src: str, browser: str | None) -> dict:
    """For the Connections screen's Test button: can vidscope reach this link, and with which login?"""
    plat = detect_platform(src)
    d, spec, tried = probe_login(src, plat, browser)
    if not d:
        update_ytdlp_once()
        d, spec, tried2 = probe_login(src, plat, browser)
        tried += [f"after update, {t}" for t in tried2]
    if d:
        record_status(plat, True, spec)
        remember_browser(spec)
        return {"ok": True, "via": browser_label(spec), "title": d.get("title") or d.get("description", "")[:80],
                "platform": plat, "tried": tried}
    record_status(plat, False, None, "; ".join(tried))
    return {"ok": False, "platform": plat, "tried": tried, "hint": login_hint(plat, tried).strip()}


def download(src: str, work: Path, plat: str, browser: str | None,
             comments: bool, max_comments: int, max_height: int = 1080,
             known_cookies: str | None = None, use_cookies: bool = True) -> Path:
    """Downloads into `work`. Returns path to the video file."""
    base = ytdlp_cmd() + [
        "--no-playlist", "--no-warnings", "--restrict-filenames",
        "-f", (f"bv*[height<={max_height}][ext=mp4]+ba[ext=m4a]/bv*[height<={max_height}]+ba/"
               f"b[height<={max_height}]/b"),
        "--merge-output-format", "mp4",
        "-o", "video.%(ext)s", "-P", str(work),
        "--write-info-json", "--write-thumbnail", "--convert-thumbnails", "jpg",
        "--write-subs", "--write-auto-subs", "--sub-langs", "en.*,en", "--sub-format", "vtt",
        "--ignore-errors",  # subtitle failures must not kill the run
    ]
    if shutil.which("deno") is None and shutil.which("node"):
        base += ["--js-runtimes", "node"]  # YouTube JS challenges need a runtime
    if comments:
        base += ["--write-comments", "--extractor-args",
                 f"youtube:max_comments={max_comments},all,{max_comments},0;comment_sort=top"]

    def attempt_all() -> tuple[Path | None, list[str]]:
        tried = []
        cands = cookie_candidates(browser, plat) if use_cookies else [None]
        if known_cookies in cands:  # the login precheck proved works goes first
            cands.remove(known_cookies)
            cands.insert(0, known_cookies)
        for spec in cands:
            if spec:
                log(f"trying with {browser_label(spec)}", "dim")
            p = subprocess.run(base + cookie_args(spec) + [src], text=True, capture_output=True, errors="replace")
            vids = [f for f in work.glob("video.*") if f.suffix in (".mp4", ".mkv", ".webm", ".mov")]
            if vids:
                remember_browser(spec)
                record_status(plat, True, spec)
                return vids[0], tried
            tried.append(f"{browser_label(spec)}: {short_error(p.stderr or p.stdout)}")
        return None, tried

    video, tried = attempt_all()
    if not video and update_ytdlp_once():
        video, tried2 = attempt_all()
        tried += [f"after update, {t}" for t in tried2]
    if video:
        return video
    record_status(plat, False, None, "; ".join(tried))
    raise RuntimeError(f"download failed for {src}\n" + "\n".join(f"  - {t}" for t in tried) + login_hint(plat, tried))


def find_info(work: Path) -> dict:
    infos = list(work.glob("*.info.json"))
    if not infos:
        return {}
    try:
        return json.loads(infos[0].read_text(errors="replace"))
    except json.JSONDecodeError:
        return {}


# --------------------------------------------------------------------------- #
# 2. probe
# --------------------------------------------------------------------------- #
def probe(video: Path) -> dict:
    p = run(["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(video)])
    d = json.loads(p.stdout)
    v = next((s for s in d["streams"] if s.get("codec_type") == "video"), {})
    a = next((s for s in d["streams"] if s.get("codec_type") == "audio"), None)

    def frac(x):
        try:
            n, m = str(x).split("/")
            return round(float(n) / float(m), 3) if float(m) else None
        except Exception:
            return None

    w, h = v.get("width"), v.get("height")
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = abs(int(sd["rotation"]))
    if rot in (90, 270) and w and h:
        w, h = h, w
    dur = float(d["format"].get("duration") or v.get("duration") or 0)
    try:
        vdur = float(v.get("duration") or 0) or dur
    except (TypeError, ValueError):
        vdur = dur
    return {
        "duration_s": round(dur, 3),
        "video_duration_s": round(min(vdur, dur) if dur else vdur, 3),
        "width": w, "height": h,
        "orientation": ("vertical" if h and w and h > w else "horizontal" if w and h and w > h else "square"),
        "aspect_ratio": f"{w}:{h}" if w and h else None,
        "fps": frac(v.get("avg_frame_rate")) or frac(v.get("r_frame_rate")),
        "video_codec": v.get("codec_name"),
        "total_bitrate_kbps": round(int(d["format"].get("bit_rate", 0)) / 1000) if d["format"].get("bit_rate") else None,
        "has_audio": a is not None,
        "audio_codec": a.get("codec_name") if a else None,
        "audio_channels": a.get("channels") if a else None,
        "audio_sample_rate": int(a["sample_rate"]) if a and a.get("sample_rate") else None,
        "file_size_mb": round(video.stat().st_size / 1e6, 2),
    }


# --------------------------------------------------------------------------- #
# 3. visual scan: scene scores, black, freeze
# --------------------------------------------------------------------------- #
def _parse_meta(path: Path) -> tuple[list[tuple[float, float]], list[float], list[float]]:
    scores, fs, fe, cur_t = [], [], [], None
    if not path.exists():
        return scores, fs, fe
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("frame:"):
            m = re.search(r"pts_time:([\d.]+)", line)
            cur_t = float(m.group(1)) if m else None
        elif "lavfi.scene_score=" in line and cur_t is not None:
            scores.append((cur_t, float(line.split("=")[1])))
        elif "freezedetect.freeze_start=" in line:
            fs.append(float(line.split("=")[1]))
        elif "freezedetect.freeze_end=" in line:
            fe.append(float(line.split("=")[1]))
    path.unlink()
    return scores, fs, fe


def visual_scan(video: Path, work: Path, fps: float | None) -> dict:
    """
    One decode, two passes:
      fine   = every frame: scene score (hard cuts), black dips, freeze frames
      coarse = 5 fps scene score: catches dissolves, whips, zoom/slide transitions
               that the per-frame score smooths away
    """
    fine, coarse = "_fine.txt", "_coarse.txt"
    fc = ("[0:v]scale=320:-2,split=2[a][b];"
          "[a]blackdetect=d=0.06:pix_th=0.10,freezedetect=n=0.003:d=0.8,"
          f"select='gte(scene\\,0)',metadata=print:file={fine}[o1];"
          f"[b]fps=5,select='gte(scene\\,0)',metadata=print:file={coarse}[o2]")
    p = run(["ffmpeg", "-hide_banner", "-nostats", "-threads", "0", "-i", str(video),
             "-filter_complex", fc, "-map", "[o1]", "-f", "null", "-",
             "-map", "[o2]", "-f", "null", "-"], cwd=work, check=False)
    scores, freeze_starts, freeze_ends = _parse_meta(work / fine)
    coarse_scores, _, _ = _parse_meta(work / coarse)
    if not scores:
        log("frame scan returned no data: " + (p.stderr or "")[-400:], "warn")
    blacks = [{"start": float(a), "end": float(b), "duration": float(c)}
              for a, b, c in re.findall(r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)",
                                        p.stderr or "")]
    freezes = []
    for i, s in enumerate(freeze_starts):
        e = freeze_ends[i] if i < len(freeze_ends) else None
        freezes.append({"start": s, "end": e, "duration": round(e - s, 2) if e else None})
    return {"scores": scores, "coarse_scores": coarse_scores,
            "black_segments": blacks, "freeze_segments": freezes}


def find_cuts(scores: list[tuple[float, float]], threshold: float, min_gap: float = 0.25) -> list[dict]:
    """
    Hard cuts, two ways:
      - absolute: scene score >= threshold
      - adaptive: an isolated spike >= 0.18 that is at least 5x the surrounding
        frames (catches cuts between similar-looking shots, e.g. screen recording
        to talking head in the same warm room, while ignoring sustained camera motion)
    """
    vals = [s for _, s in scores]
    raw = []
    for i, (t, s) in enumerate(scores):
        if t <= 0.05:
            continue
        if s >= threshold:
            raw.append((t, s, "abs"))
            continue
        if s >= 0.18:
            nb = vals[max(0, i - 8):i] + vals[i + 1:i + 9]
            local = sum(nb) / len(nb) if nb else 0.0
            if s >= 5 * (local + 0.01):
                raw.append((t, s, "adaptive"))
    cuts: list[dict] = []
    for t, s, kind in raw:
        if cuts and t - cuts[-1]["t"] < min_gap:
            if s > cuts[-1]["score"]:
                cuts[-1] = {"t": t, "score": round(s, 3), "kind": kind}
            continue
        cuts.append({"t": t, "score": round(s, 3), "kind": kind})
    return cuts


def find_gradual(coarse: list[tuple[float, float]], cuts: list[dict], blacks: list[dict],
                 min_score: float = 0.12) -> list[dict]:
    """
    Gradual transition / heavy-motion candidates from the 5 fps pass: a big change
    over 0.2s with no hard cut nearby (dissolve, whip pan, zoom punch, slide,
    push, fast camera move). Claude labels each one from the frames.
    """
    cut_times = [c["t"] for c in cuts]
    raw = [(t, s) for t, s in coarse
           if s >= min_score and t > 0.1 and not any(abs(t - ct) <= 0.35 for ct in cut_times)]
    out: list[dict] = []
    for t, s in raw:
        if out and t - out[-1]["end"] <= 0.45:
            out[-1]["end"] = round(t, 3)
            out[-1]["peak"] = max(out[-1]["peak"], round(s, 3))
            continue
        out.append({"start": round(max(0, t - 0.2), 3), "end": round(t, 3), "peak": round(s, 3)})
    for g in out:
        g["near_black_dip"] = any(b["start"] - 0.3 <= g["end"] and g["start"] <= b["end"] + 0.3 for b in blacks)
    out.sort(key=lambda x: x["peak"], reverse=True)
    return sorted(out[:40], key=lambda x: x["start"])


def build_shots(cuts: list[dict], duration: float) -> list[dict]:
    bounds = [0.0] + [c["t"] for c in cuts] + [duration]
    shots = []
    for i in range(len(bounds) - 1):
        s, e = bounds[i], bounds[i + 1]
        if e - s <= 0.01:
            continue
        shots.append({"n": len(shots) + 1, "start": round(s, 3), "end": round(e, 3),
                      "duration": round(e - s, 3)})
    return shots


def pacing(shots: list[dict], cuts: list[dict], duration: float) -> dict:
    if not duration:
        return {}
    lens = [s["duration"] for s in shots] or [duration]
    n_buckets = 10 if duration > 20 else max(1, int(duration // 3))
    size = duration / n_buckets
    buckets = []
    for b in range(n_buckets):
        a, z = b * size, (b + 1) * size
        n = sum(1 for c in cuts if a <= c["t"] < z)
        buckets.append({"from": round(a, 1), "to": round(z, 1), "cuts": n,
                        "cuts_per_min": round(n / (size / 60), 1)})
    first3 = sum(1 for c in cuts if c["t"] < 3.0)
    return {
        "total_cuts": len(cuts),
        "shots": len(shots),
        "cuts_per_minute": round(len(cuts) / (duration / 60), 1),
        "avg_shot_s": round(statistics.mean(lens), 2),
        "median_shot_s": round(statistics.median(lens), 2),
        "shortest_shot_s": round(min(lens), 2),
        "longest_shot_s": round(max(lens), 2),
        "cuts_in_first_3s": first3,
        "time_to_first_cut_s": round(cuts[0]["t"], 2) if cuts else None,
        "timeline_buckets": buckets,
    }


# --------------------------------------------------------------------------- #
# 4. audio scan
# --------------------------------------------------------------------------- #
def audio_scan(video: Path, duration: float) -> dict:
    p = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-vn",
             "-af", "silencedetect=n=-35dB:d=0.5,ebur128=peak=true",
             "-f", "null", "-"], check=False)
    err = p.stderr or ""
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", err)]
    ends = [(float(a), float(b)) for a, b in re.findall(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", err)]
    silences = []
    for i, s in enumerate(starts):
        if i < len(ends):
            silences.append({"start": round(max(0, s), 2), "end": round(ends[i][0], 2),
                             "duration": round(ends[i][1], 2)})
        else:
            silences.append({"start": round(max(0, s), 2), "end": round(duration, 2),
                             "duration": round(duration - s, 2)})
    summary = err[err.rfind("Summary:"):] if "Summary:" in err else ""

    def grab(pattern):
        m = re.search(pattern, summary)
        return float(m.group(1)) if m else None

    total_sil = sum(s["duration"] for s in silences)
    return {
        "integrated_lufs": grab(r"I:\s*(-?[\d.]+)\s*LUFS"),
        "loudness_range_lu": grab(r"LRA:\s*(-?[\d.]+)\s*LU"),
        "true_peak_dbfs": grab(r"Peak:\s*(-?[\d.]+)\s*dBFS"),
        "silences_over_0_5s": silences,
        "total_silence_s": round(total_sil, 2),
        "silence_pct": pct(total_sil, duration),
        "note": "Platform targets are roughly -14 LUFS (YouTube) and -14 to -16 LUFS for short-form; "
                "silence here means below -35 dB, so music beds hide pauses.",
    }


# --------------------------------------------------------------------------- #
# 5. frames
# --------------------------------------------------------------------------- #
def grab_frame(video: Path, t: float, out: Path, max_dim: int) -> bool:
    vf = f"scale='if(gt(iw,ih),{max_dim},-2)':'if(gt(iw,ih),-2,{max_dim})'"
    for back in (0.0, 0.25, 0.6, 1.2):  # seeking near the very end can return nothing
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", f"{max(0, t - back):.3f}", "-i", str(video), "-frames:v", "1",
                        "-vf", vf, "-q:v", "3", str(out)], capture_output=True, text=True)
        if out.exists() and out.stat().st_size > 0:
            return True
    return False


MODE_FRAME_SIZE = {"style": 768, "info": 1280, "full": 1024}


def plan_frames(duration: float, cuts: list[dict], gradual: list[dict], max_frames: int,
                fps: float | None, mode: str = "full") -> list[dict]:
    """
    Choose timestamps to extract, per mode:
      style: hook every 0.5s, before/after pair for each cut, gradual transitions, gap fill
      info:  dense even coverage (screen text, UI, slides) + first frame of each new shot
      full:  style plan plus extra coverage
    Budget scales with length so a 12s clip doesn't burn 90 images.
    """
    per_sec = {"style": 1.5, "info": 2.0, "full": 1.5}[mode]
    budget = int(min(max_frames, 20 + duration * per_sec))
    fdur = 1.0 / (fps or 30.0)
    end_t = max(0.0, duration - 0.15)
    plan: list[dict] = []

    if mode in ("style", "full"):
        for t in [x * 0.5 for x in range(7)]:
            if t < duration:
                plan.append({"t": t, "role": "hook", "label": f"hook @{t:.1f}s"})
    else:
        plan.append({"t": 0.0, "role": "hook", "label": "opening frame"})
    plan.append({"t": end_t, "role": "ending", "label": "final frame (CTA / end card)"})

    if mode in ("style", "full"):
        remaining = budget - len(plan)
        pair_budget = max(0, int(remaining * (0.65 if mode == "style" else 0.5)) // 2)
        chosen = cuts
        if len(cuts) > pair_budget:
            step = len(cuts) / pair_budget if pair_budget else 0
            chosen = [cuts[int(i * step)] for i in range(pair_budget)]
        for c in chosen:
            plan.append({"t": max(0.0, c["t"] - 2 * fdur), "role": "cut_out", "cut_t": c["t"],
                         "label": f"cut @{c['t']:.2f}s OUT (last frame before)"})
            plan.append({"t": min(end_t, c["t"] + 3 * fdur), "role": "cut_in", "cut_t": c["t"],
                         "label": f"cut @{c['t']:.2f}s IN (first frame after)"})
        remaining = budget - len(plan)
        for g in gradual[: max(0, remaining // 3) // 2]:
            plan.append({"t": max(0.0, g["start"] - 0.15), "role": "grad_from",
                         "label": f"gradual transition? {g['start']:.2f}-{g['end']:.2f}s (before)"})
            plan.append({"t": min(end_t, g["end"] + 0.35), "role": "grad_to",
                         "label": f"gradual transition? {g['start']:.2f}-{g['end']:.2f}s (after)"})
    else:  # info: one frame shortly into each new shot (new scene = possibly new info)
        shot_budget = budget // 2
        chosen = cuts if len(cuts) <= shot_budget else [cuts[int(i * len(cuts) / shot_budget)] for i in range(shot_budget)]
        for c in chosen:
            t = min(end_t, c["t"] + 0.4)
            plan.append({"t": t, "role": "shot", "label": f"new shot @{c['t']:.2f}s (+0.4s)"})

    # fill the biggest gaps until the budget is used (long shots, text changes, b-roll)
    remaining = budget - len(plan)
    min_gap = 0.5 if mode != "info" else 0.75
    while remaining > 0:
        times = sorted({round(f["t"], 3) for f in plan} | {0.0, end_t})
        gaps = sorted(((b - a, a, b) for a, b in zip(times, times[1:])), reverse=True)
        if not gaps or gaps[0][0] < 2 * min_gap:
            break
        _, a, b = gaps[0]
        t = (a + b) / 2
        plan.append({"t": t, "role": "coverage", "label": f"coverage @{t:.1f}s"})
        remaining -= 1

    rank = {"hook": 0, "cut_out": 1, "cut_in": 1, "shot": 1, "grad_from": 2, "grad_to": 2,
            "ending": 3, "coverage": 4}
    plan.sort(key=lambda x: (x["t"], rank[x["role"]]))
    return plan


def extract_frames(video: Path, work: Path, plan: list[dict], max_dim: int, folder: str) -> list[dict]:
    fdir = work / folder
    fdir.mkdir(exist_ok=True)
    for i, f in enumerate(plan):
        f["file"] = f"{folder}/{i:03d}_{f['role']}_{f['t']:08.2f}s.jpg"
    with cf.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
        ok = list(ex.map(lambda f: grab_frame(video, f["t"], work / f["file"], max_dim), plan))
    return [f for f, good in zip(plan, ok) if good]


def dedup_frames(work: Path, frames: list[dict], min_changed: float = 0.006) -> tuple[list[dict], int]:
    """
    Drop frames that look the same as the previous kept frame (talking head with no
    change, static slide, paused screen). A frame is kept if more than 0.6% of its
    pixels changed noticeably, so a single new caption word still counts as new.
    Cut pairs, the first frame and the end card are always kept. Saves image tokens.
    """
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return frames, 0
    protected = {"cut_out", "cut_in", "ending"}
    kept, dropped, last_img = [], 0, None
    for f in frames:
        p = work / f["file"]
        try:
            img = Image.open(p).convert("L").resize((128, 128))
        except Exception:
            kept.append(f)
            continue
        is_first = not kept
        if last_img is not None and f["role"] not in protected and not is_first:
            changed = ImageChops.difference(img, last_img).point(lambda v: 255 if v > 30 else 0).histogram()[255]
            if changed / (128 * 128) < min_changed:
                p.unlink(missing_ok=True)
                dropped += 1
                continue
        kept.append(f)
        last_img = img
    return kept, dropped


def contact_sheet(video: Path, work: Path, duration: float) -> str | None:
    n = 48 if duration > 60 else 24 if duration > 20 else 12
    cols = 8 if n >= 24 else 6
    rows = -(-n // cols)
    interval = max(duration / n, 0.1)
    out = work / "contact_sheet.jpg"
    p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video),
                        "-vf", f"fps=1/{interval:.4f},scale=240:-2,tile={cols}x{rows}:padding=4:margin=4",
                        "-frames:v", "1", "-q:v", "4", str(out)], capture_output=True, text=True)
    return out.name if p.returncode == 0 and out.exists() else None


# --------------------------------------------------------------------------- #
# 6. transcript
# --------------------------------------------------------------------------- #
def extract_audio(video: Path, work: Path) -> Path:
    wav = work / "_audio16k.wav"
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
    return wav


def transcribe(video: Path, work: Path, model: str | None, lang: str | None,
               words: bool = True) -> dict | None:
    wav = extract_audio(video, work)
    try:
        if IS_APPLE_SILICON:
            try:
                import mlx_whisper
                repo = model or "mlx-community/whisper-large-v3-turbo"
                log(f"transcribing locally with mlx-whisper ({repo.split('/')[-1]})", "dim")
                r = mlx_whisper.transcribe(str(wav), path_or_hf_repo=repo, word_timestamps=words,
                                           language=lang, condition_on_previous_text=False)
                return {"engine": f"mlx-whisper:{repo}", "language": r.get("language"),
                        "segments": [{"start": s["start"], "end": s["end"], "text": s["text"].strip(),
                                      "words": [{"w": w["word"].strip(), "s": w["start"], "e": w["end"]}
                                                for w in s.get("words", [])]}
                                     for s in r.get("segments", [])]}
            except ImportError:
                pass
        try:
            from faster_whisper import WhisperModel
            name = model or ("large-v3-turbo" if IS_APPLE_SILICON else "small")
            log(f"transcribing locally with faster-whisper ({name})", "dim")
            wm = WhisperModel(name, device="auto", compute_type="int8")
            segs, info = wm.transcribe(str(wav), word_timestamps=words, language=lang, vad_filter=True)
            out = []
            for s in segs:
                out.append({"start": s.start, "end": s.end, "text": s.text.strip(),
                            "words": [{"w": w.word.strip(), "s": w.start, "e": w.end} for w in (s.words or [])]})
            return {"engine": f"faster-whisper:{name}", "language": info.language, "segments": out}
        except ImportError:
            log("no local Whisper installed (run install.sh); falling back to platform subtitles", "warn")
            return None
    finally:
        wav.unlink(missing_ok=True)


def parse_vtt(path: Path) -> dict | None:
    txt = path.read_text(errors="replace")
    segs = []

    def secs(x):
        parts = x.replace(",", ".").split(":")
        parts = [float(p) for p in parts]
        while len(parts) < 3:
            parts.insert(0, 0.0)
        return parts[0] * 3600 + parts[1] * 60 + parts[2]

    prev_lines: list[str] = []
    for block in re.split(r"\n\s*\n", txt):
        m = re.search(r"([\d:.]+)\s*-->\s*([\d:.]+)", block)
        if not m:
            continue
        a, b = secs(m.group(1)), secs(m.group(2))
        lines = [re.sub(r"<[^>]+>", "", l).strip() for l in block.split("\n")
                 if "-->" not in l and not l.strip().isdigit()]
        lines = [re.sub(r"\s+", " ", l) for l in lines if l]
        # YouTube auto-subs roll: each cue repeats the previous line. Keep only new lines.
        new = [l for l in lines if l not in prev_lines]
        prev_lines = lines
        if not new or b - a < 0.05:
            continue
        segs.append({"start": a, "end": b, "text": " ".join(new), "words": []})
    return {"engine": f"platform subtitles ({path.name})", "language": None, "segments": segs} if segs else None


def speech_metrics(tr: dict | None, duration: float) -> dict:
    if not tr or not tr.get("segments"):
        return {"has_speech": False}
    segs = tr["segments"]
    words = [w for s in segs for w in s.get("words", [])]
    text = " ".join(s["text"] for s in segs)
    n_words = len(words) if words else len(text.split())
    speech_time = sum(max(0, s["end"] - s["start"]) for s in segs)
    low = " " + re.sub(r"[^a-z' ]", " ", text.lower()) + " "
    fillers = {f: len(re.findall(rf"(?<![a-z']){re.escape(f)}(?![a-z'])", low)) for f in FILLERS}
    fillers = {k: v for k, v in fillers.items() if v}
    gaps = []
    if words:
        for a, b in zip(words, words[1:]):
            g = b["s"] - a["e"]
            if g > 0.6:
                gaps.append({"at": round(a["e"], 2), "gap_s": round(g, 2)})
    first = words[0]["s"] if words else segs[0]["start"]
    return {
        "has_speech": True,
        "word_count": n_words,
        "first_word_at_s": round(first, 2),
        "wpm_overall": round(n_words / (duration / 60), 1) if duration else None,
        "wpm_while_talking": round(n_words / (speech_time / 60), 1) if speech_time else None,
        "speech_coverage_pct": pct(speech_time, duration),
        "filler_counts": fillers,
        "filler_note": "'like', 'right', 'actually' are often legit words; treat counts as an upper bound.",
        "pauses_over_0_6s": gaps[:50],
        "longest_pause_s": max((g["gap_s"] for g in gaps), default=0),
        "language": language_metrics(tr),
    }


LANG_STOP = set("the a an and or but so to of in on at for with is are was were be it this that i you we they my your our "
                "their me us them as if then just like do does did not no yes".split())


def language_metrics(tr: dict | None) -> dict:
    """Cheap, code-computed delivery stats used by style mode."""
    if not tr or not tr.get("segments"):
        return {}
    text = " ".join(s["text"] for s in tr["segments"])
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]
    words = re.findall(r"[a-zA-Z']+", text.lower())
    if not words:
        return {}
    lens = [len(re.findall(r"[a-zA-Z']+", x)) for x in sentences] or [len(words)]
    grams: dict[str, int] = {}
    for n in (2, 3, 4):
        for i in range(len(words) - n + 1):
            g = words[i:i + n]
            if all(w in LANG_STOP for w in g):
                continue
            k = " ".join(g)
            grams[k] = grams.get(k, 0) + 1
    rep = sorted(((v, k) for k, v in grams.items() if v >= 2), reverse=True)[:15]
    cnt = lambda ws: sum(words.count(w) for w in ws)
    return {
        "sentences": len(sentences),
        "avg_words_per_sentence": round(statistics.mean(lens), 1),
        "shortest_sentence_words": min(lens), "longest_sentence_words": max(lens),
        "questions_asked": text.count("?"),
        "you_count": cnt(["you", "your", "you're", "yourself"]),
        "i_count": cnt(["i", "i'm", "my", "me", "i've"]),
        "we_count": cnt(["we", "our", "us", "we're"]),
        "repeated_phrases": [{"phrase": k, "times": v} for v, k in rep],
        "opening_line": sentences[0][:200] if sentences else "",
        "closing_line": sentences[-1][:200] if sentences else "",
    }


def write_transcripts(tr: dict, work: Path) -> None:
    (work / "transcript.json").write_text(json.dumps(tr, indent=2))
    lines = [f"[{ts(s['start'])}] {s['text']}" for s in tr["segments"]]
    (work / "transcript.txt").write_text("\n".join(lines) + "\n")
    srt = []
    for i, s in enumerate(tr["segments"], 1):
        srt.append(f"{i}\n{srt_ts(s['start'])} --> {srt_ts(s['end'])}\n{s['text']}\n")
    (work / "transcript.srt").write_text("\n".join(srt))


def words_in(tr: dict | None, a: float, b: float) -> str:
    if not tr:
        return ""
    words = [w for s in tr["segments"] for w in s.get("words", [])]
    if words:
        return " ".join(w["w"] for w in words if a <= (w["s"] + w["e"]) / 2 < b).strip()
    return " ".join(s["text"] for s in tr["segments"] if s["start"] < b and s["end"] > a).strip()


# --------------------------------------------------------------------------- #
# 7. metadata + engagement
# --------------------------------------------------------------------------- #
URL_RE = re.compile(r"https?://[^\s)>\]\"']+")


def meta_summary(info: dict, plat: str, src: str) -> dict:
    desc = info.get("description") or ""
    title = info.get("title") or ""
    full = f"{title}\n{desc}"
    upload = info.get("upload_date")
    upload_iso, age_days = None, None
    if upload and re.match(r"^\d{8}$", upload):
        d = dt.date(int(upload[:4]), int(upload[4:6]), int(upload[6:]))
        upload_iso = d.isoformat()
        age_days = max(1, (dt.date.today() - d).days)
    elif info.get("timestamp"):
        d = dt.datetime.fromtimestamp(info["timestamp"]).date()
        upload_iso = d.isoformat()
        age_days = max(1, (dt.date.today() - d).days)
    views, likes = info.get("view_count") or info.get("play_count"), info.get("like_count")
    comments, reposts = info.get("comment_count"), info.get("repost_count")
    followers = info.get("channel_follower_count")
    eng = sum(x or 0 for x in (likes, comments, reposts))
    return {
        "source_url": info.get("webpage_url") or src,
        "platform": plat,
        "extractor": info.get("extractor_key"),
        "id": info.get("id"),
        "title": title,
        "description_caption": desc,
        "creator": info.get("uploader") or info.get("channel") or info.get("creator"),
        "creator_handle": next((h for h in (info.get("channel"), info.get("uploader_id"), info.get("channel_id"))
                               if h and not str(h).isdigit()), info.get("uploader_id")),
        "creator_url": info.get("uploader_url") or info.get("channel_url"),
        "creator_followers": followers,
        "upload_date": upload_iso,
        "age_days": age_days,
        "views": views, "likes": likes, "comments": comments, "reposts_shares": reposts,
        "like_rate_pct": pct(likes, views),
        "comment_rate_pct": pct(comments, views),
        "engagement_rate_pct": pct(eng, views) if views else None,
        "views_per_day": round(views / age_days) if views and age_days else None,
        "views_to_followers_x": round(views / followers, 2) if views and followers else None,
        "tags": info.get("tags") or [],
        "hashtags": sorted(set(re.findall(r"#(\w+)", full))),
        "mentions": sorted(set(re.findall(r"@([\w.]+)", full))),
        "links_in_caption": sorted(set(URL_RE.findall(full))),
        "categories": info.get("categories") or [],
        "chapters": [{"start": c.get("start_time"), "title": c.get("title")} for c in (info.get("chapters") or [])],
        "music_track": info.get("track"), "music_artist": info.get("artist") or info.get("artists"),
        "language": info.get("language"),
        "age_limit": info.get("age_limit"),
        "is_live_recording": info.get("was_live"),
        "thumbnail_url": info.get("thumbnail"),
    }


def top_comments(info: dict, n: int = 40) -> list[dict]:
    cs = info.get("comments") or []
    cs = [c for c in cs if c.get("text")]
    cs.sort(key=lambda c: c.get("like_count") or 0, reverse=True)
    return [{"author": c.get("author"), "likes": c.get("like_count"),
             "text": (c.get("text") or "")[:500], "is_reply": c.get("parent") not in (None, "root"),
             "by_creator": bool(c.get("author_is_uploader"))} for c in cs[:n]]


# --------------------------------------------------------------------------- #
# 8. prompts per mode
# --------------------------------------------------------------------------- #
COMMON = """
You are doing a forensic teardown of ONE video for a marketer who makes content.
Everything you need is in the current folder.

INPUTS
  - {context}: machine data (metadata, caption, engagement math, specs, pacing, audio,
    speech + language metrics, timestamped transcript, shot list with words per shot,
    comments, and the list of frame images with timestamp and role)
  - every image listed under "Frames to read". cut_out/cut_in pairs are the last frame
    before and first frame after a cut. Also contact_sheet.jpg and thumbnail.jpg if listed.

EFFICIENCY (follow exactly)
  - Read {context} first, in one call.
  - Read the frame images in parallel batches: up to 10 Read calls in a single turn.
  - Read each file once. Don't list directories, don't re-read.
  - Then write the report in one final message.

RULES
  - Ground everything in the transcript, frames, caption or metadata. Cite times like [0:04.2].
  - Numbers in {context} were computed by code. Use them as given, never invent stats.
  - If something can't be determined, write "not determinable".
  - Never use em-dashes. Use commas, colons, periods or parentheses. Straight quotes only.
  - Be blunt and specific. No filler or hype words.
  - Output ONLY the markdown report, no preamble.
"""

WEB_RULES = """
WEB RESEARCH (keep it tight: one search per item, fetch a page only if the search result
doesn't show the official site)
  - Verify every tool, app, product, brand, book, course, site or person mentioned (spoken,
    on screen, caption, creator's pinned comment). Give the official URL you actually found.
    Never guess a URL. Mark "unverified" if you couldn't confirm it.
  - Fact-check concrete claims and stats. Verdict + source URL.
"""

S = {
"tldr": "## {n}. TL;DR\n3 to 5 bullets: what it is, the core promise, why it works or doesn't, the one thing to take.",
"vitals": "## {n}. Vitals\nTable: platform, creator, posted, duration, format, views, likes, comments, shares, engagement rate, views/day, views vs followers, cuts/min, avg shot, WPM, LUFS. Use context values only.",
"hook": "## {n}. Hook teardown (0 to 3s)\nVisual at 0.0s, motion, on-screen text verbatim, first spoken words and time to first word, audio, pattern interrupt, hook type. Score 1 to 10 with reasons. Then 2 alternative hooks in the same pattern.",
"structure": "## {n}. Structure and beat map\nTable of beats with timestamps: hook, setup, each point, re-hooks and open loops, payoff, CTA. Name every retention device used.",
"delivery": """## {n}. Delivery and language (how it's said)
- Voice and tone, energy, persona (teacher, friend, insider, skeptic...), humor devices, eye contact.
- Pace: use WPM, pauses and the language metrics from context. Where they speed up or pause for effect.
- Sentence patterns: typical length, fragments vs full sentences, how each point opens, how they
  move between points, how they handle proof, how they phrase the CTA.
- Phrase bank table: | Line (verbatim) | Time | Job (hook / re-hook / transition / proof / CTA / punchline) | Reusable pattern with [blanks] |
  Include every line that does a job. Patterns must work for any topic.""",
"shots": """## {n}. Shot list and transitions
| # | Time | Dur | Transition IN | Shot type | Framing / camera | On-screen text (verbatim) | Said |
One row per shot (if over 40 shots, group similar runs but cover every transition type).
Transition types: hard cut, jump cut, match cut, J/L-cut, whip pan, zoom punch-in, zoom out, dissolve, fade to/from black, slide/push, mask/wipe, glitch, flash, morph, speed ramp.
Shot types: talking head, b-roll, screen recording, product shot, text card, meme/stock, green screen, split screen, reaction, POV, UGC-style.
Then a transition inventory: | Type | Count | Example times |""",
"edit": """## {n}. Editing recipe (to recreate the look)
Captions (font look, size, color, stroke, position, word-by-word vs line, highlighted words, emojis), zooms and punch-ins with how often, b-roll ratio, overlays, arrows, stickers, SFX (inferred from visuals, say "inferred"), music presence and energy, color grade, lighting, mic quality, framing, setting, wardrobe. Pacing from the timeline buckets. Production level (phone vs pro) and likely editor, marked as estimates. End with a checklist someone could follow in any editor.""",
"knowledge": """## {n}. Complete knowledge extraction (in order, nothing skipped)
Walk the whole video in chunks (each topic or about every 30 to 60s). For each chunk use a header
"### [start-end] topic" and list EVERY fact, step, setting, number, example, name, prompt, warning
and opinion given. Add information that only appears on screen (UI labels, values, code, URLs,
slide text) marked [screen]. This section must cover the full duration with no gaps.""",
"steps": "## {n}. Step-by-step (if anything is taught)\nNumbered, reproducible steps with exact values, settings, menu paths and prompts as shown or said. Write \"no tutorial content\" if none.",
"tools": "## {n}. Tools, products, brands, people, resources\n| Name | Type | Where + time (said / screen / caption) | What it is / how it's used here | Official link (verified) | Price if stated in video |\nThen \"Identified visually, not named\" for recognizable UIs or products on screen.",
"resources": "## {n}. Links and resources\nEvery URL, handle, lead magnet, template, course or download mentioned anywhere (caption, screen, speech, creator comments).",
"claims": "## {n}. Claims and numbers check\n| Claim | Time | Verdict (verified / plausible / unverified / misleading / false) | Source |",
"frameworks": "## {n}. Frameworks and mental models\nNamed or implied frameworks, rules of thumb and decision criteria, stated so they can be reused.",
"gaps": "## {n}. Gaps and caveats\nWhat the video skips, assumes, oversimplifies or may have outdated, and what you would still need to actually do it.",
"cta": "## {n}. CTA and funnel\nEvery CTA (spoken, screen, caption, pinned comment), comment-keyword DM automation, lead magnet, link in bio, product sold, affiliate links, sponsorship and whether it's disclosed.",
"caption": "## {n}. Caption, title, hashtags, search\nWhat the caption/title does, first line, keywords, hashtag strategy, on-screen keywords for search, thumbnail or cover if available.",
"audience": "## {n}. Audience reaction\nFrom comments: themes, sentiment, objections, questions asked (each is a content idea), creator replies, extra info found in comments. Write \"no comments fetched\" if none.",
"why": "## {n}. Why it performed (or didn't)\nEvidence-based hypotheses ranked by likely impact, each tied to a moment or a data point.",
"weak": "## {n}. Weak spots\nWhat hurts retention or trust, with times, and the fix.",
"replicate": """## {n}. Replicate it in your own style
1. Format template: each beat with target duration and what goes in it.
2. Edit recipe in 5 to 8 checklist lines (cut rate, caption style, transitions, zooms, music).
3. Script skeleton with [blanks] that follows the same beat structure and phrase patterns, without reusing their exact lines.
4. 3 remix angles for a marketing educator, each with a hook line.""",
"flags": "## {n}. Red flags and compliance\nUndisclosed ads, AI voice/visual signs, reposted or stolen content signs (watermarks, crops), misleading claims, music rights risk. \"None found\" if clean.",
"coverage": "## {n}. Coverage check\n| Transcript range | Covered in section |\nThe ranges must add up to the full duration. Any part with no information value: say so (e.g. \"intro banter\").",
}

MODE_SECTIONS = {
    "style": ["tldr", "vitals", "hook", "structure", "delivery", "shots", "edit", "cta", "why", "weak", "replicate"],
    "info": ["tldr", "vitals", "knowledge", "steps", "tools", "resources", "claims", "frameworks", "gaps", "audience", "coverage"],
    "full": ["tldr", "vitals", "hook", "structure", "delivery", "shots", "edit", "knowledge", "steps", "tools",
             "resources", "claims", "frameworks", "gaps", "cta", "caption", "audience", "why", "weak", "replicate",
             "flags", "coverage"],
}
MODE_TITLE = {"style": "Style teardown", "info": "Knowledge extraction", "full": "Full teardown"}
MODE_TOOLS = {"style": "Read", "info": "Read,WebSearch,WebFetch", "full": "Read,WebSearch,WebFetch"}
MODE_TURNS = {"style": 20, "info": 45, "full": 55}


VITALS_INFO = ("## {n}. Vitals\nTable: platform, creator, posted, duration, format, views, likes, comments, "
               "engagement rate, views/day, views vs followers, WPM. Use context values only.")


def build_prompt(mode: str, focus: str | None) -> str:
    context = f"context_{mode}.md"
    p = COMMON.format(context=context)
    if mode != "style":
        p += WEB_RULES
    p += f"\nOUTPUT FORMAT\n# <short descriptive title> ({MODE_TITLE[mode]}: <creator>, <platform>)\n\n"
    n0 = 1
    if focus:
        p += f"## 0. Focus: {focus}\nAnswer this first, in depth.\n\n"
    for i, key in enumerate(MODE_SECTIONS[mode], n0):
        block = VITALS_INFO if (key == "vitals" and mode == "info") else S[key]
        p += block.format(n=i) + "\n\n"
    return p.strip()


# --------------------------------------------------------------------------- #
# 9. context file
# --------------------------------------------------------------------------- #
def build_context(work: Path, data: dict, tr: dict | None, frames: list[dict], mode: str,
                  focus: str | None) -> str:
    j = lambda x: json.dumps(x, indent=1, ensure_ascii=False)
    meta = data["meta"]
    meta_slim = {k: v for k, v in meta.items() if k != "description_caption" and v not in (None, [], "")}
    out = [f"# vidscope context ({mode} mode, v{VERSION})\n"]
    if focus:
        out.append(f"## USER FOCUS\n{focus}\n")
    out.append("## Metadata + engagement (computed)\n```json\n" + j(meta_slim) + "\n```\n")
    out.append("## Caption / description (verbatim)\n```\n" + (meta.get("description_caption") or "(none)") + "\n```\n")
    out.append("## Specs\n```json\n" + j(data["specs"]) + "\n```\n")
    pace = dict(data["pacing"])
    out.append("## Pacing (computed)\n```json\n" + j(pace) + "\n```\n")
    if mode != "info":
        out.append("## Hard cuts (time s, score)\n" +
                   (", ".join(f"{c['t']:.2f}({c['score']}{', adaptive' if c.get('kind') == 'adaptive' else ''})" for c in data["cuts"]) or "none") + "\n")
        out.append("## Gradual transition / heavy motion candidates (classify from frames)\n```json\n"
                   + j(data["gradual_candidates"]) + "\n```\n")
        out.append("## Black dips\n```json\n" + j(data["black_segments"]) + "\n```\n")
        out.append("## Freeze segments\n```json\n" + j(data["freeze_segments"]) + "\n```\n")
        out.append("## Audio (computed)\n```json\n" + j(data["audio"]) + "\n```\n")
    out.append("## Speech + language metrics (computed)\n```json\n" + j(data["speech"]) + "\n```\n")
    if tr:
        out.append(f"## Transcript ({tr['engine']})\n```\n" +
                   "\n".join(f"[{ts(s['start'])}-{ts(s['end'])}] {s['text']}" for s in tr["segments"]) + "\n```\n")
    else:
        out.append("## Transcript\n(no speech detected or no transcript available)\n")
    if mode != "info":
        out.append("## Shot list with words spoken per shot\n| # | start | end | dur | said |\n|---|---|---|---|---|")
        for s in data["shots"]:
            said = words_in(tr, s["start"], s["end"]).replace("|", "/")
            out.append(f"| {s['n']} | {ts(s['start'])} | {ts(s['end'])} | {s['duration']:.2f}s | {said[:300]} |")
    out.append("\n## Frames to read (file, time, role)")
    for f in frames:
        out.append(f"- {f['file']}  t={f['t']:.2f}s  {f['label']}")
    extra = [x for x in ("contact_sheet.jpg", "thumbnail.jpg") if (work / x).exists()]
    if extra:
        out.append("- " + "\n- ".join(extra))
    if mode != "style" or data["top_comments"]:
        out.append("\n## Top comments (by likes)\n```json\n" +
                   (j(data["top_comments"]) if data["top_comments"] else "[] (not fetched)") + "\n```\n")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# 10. Claude call (lean) + usage log
# --------------------------------------------------------------------------- #
USAGE_LOG = HOME_OUT / "usage.csv"


def claude_base_cmd(model: str | None, tools: str, max_turns: int, budget: float | None,
                    persist: bool) -> list[str]:
    claude = shutil.which("claude")
    if not claude:
        raise RuntimeError("claude CLI not found. Install Claude Code or rerun with --no-ai.")
    cmd = [claude, "-p", "--output-format", "json",
           "--tools", tools, "--allowedTools", tools,  # only these tools exist in the session
           "--strict-mcp-config",                      # don't load any of your MCP servers
           "--disable-slash-commands",                 # don't load skills/commands
           "--max-turns", str(max_turns)]
    if budget:
        cmd += ["--max-budget-usd", f"{budget:.2f}"]
    if not persist:
        cmd += ["--no-session-persistence"]
    if model:
        cmd += ["--model", model]
    return cmd


def call_claude(cmd: list[str], prompt: str, work: Path) -> dict:
    p = subprocess.run(cmd, input=prompt, cwd=work, text=True, capture_output=True, errors="replace")
    try:
        res = json.loads(p.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude -p failed ({p.returncode}):\n{(p.stderr or p.stdout)[-1500:]}")
    if isinstance(res, list):  # some versions emit an array of messages
        res = next((m for m in reversed(res) if m.get("type") == "result"), {})
    return res


def log_usage(src: str, mode: str, model: str | None, res: dict, seconds: float, note: str = "") -> float:
    cost = float(res.get("total_cost_usd") or 0)
    u = res.get("usage") or {}
    new = not USAGE_LOG.exists()
    USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with USAGE_LOG.open("a") as fh:
        if new:
            fh.write("date,mode,model,cost_usd_est,input_tokens,cache_read_tokens,cache_write_tokens,"
                     "output_tokens,turns,seconds,note,source\n")
        fh.write(",".join(str(x) for x in [
            dt.datetime.now().strftime("%Y-%m-%d %H:%M"), mode, model or "default", f"{cost:.4f}",
            u.get("input_tokens", ""), u.get("cache_read_input_tokens", ""),
            u.get("cache_creation_input_tokens", ""), u.get("output_tokens", ""),
            res.get("num_turns", ""), int(seconds), note, '"' + src.replace('"', "") + '"']) + "\n")
    return cost


def show_usage() -> None:
    if not USAGE_LOG.exists():
        print("no runs logged yet")
        return
    import csv
    rows = list(csv.DictReader(USAGE_LOG.open()))
    now = dt.datetime.now()

    def total(pred):
        sel = [r for r in rows if pred(dt.datetime.strptime(r["date"], "%Y-%m-%d %H:%M"))]
        return len(sel), sum(float(r["cost_usd_est"] or 0) for r in sel)

    for label, pred in [("last 30 days", lambda d: (now - d).days < 30),
                        (f"{now.year}", lambda d: d.year == now.year),
                        ("all time", lambda d: True)]:
        n, c = total(pred)
        print(f"{label:>13}: {n:4d} Claude calls   ${c:8.2f} est.   avg ${c / n if n else 0:.2f}/call")
    by_mode: dict[str, list[float]] = {}
    for r in rows:
        by_mode.setdefault(r["mode"], []).append(float(r["cost_usd_est"] or 0))
    print("      by mode: " + "   ".join(f"{m} avg ${sum(v) / len(v):.2f} ({len(v)})" for m, v in by_mode.items()))
    print("Estimates come from Claude Code's API-rate math. On a Claude subscription you aren't billed per run;\n"
          "the number tells you how hard each run hits your plan limits.")


def clean_dashes(text: str) -> str:
    text = re.sub(r"\s*\u2014\s*", ", ", text)
    text = re.sub(r"(?<=\d)\u2013(?=\d)", "-", text)
    return re.sub(r"\s*\u2013\s*", ", ", text)


def run_claude(work: Path, mode: str, args, src: str) -> tuple[str, dict]:
    t0 = time.time()
    prompt_file = work / f"_prompt_{mode}.txt"
    prompt_file.write_text(build_prompt(mode, args.focus))
    want_fill = args.fill_gaps if args.fill_gaps is not None else (mode == "info")
    cmd = claude_base_cmd(args.model, MODE_TOOLS[mode], MODE_TURNS[mode], args.max_budget, persist=want_fill)
    cmd += ["--system-prompt-file", prompt_file.name]
    res = call_claude(cmd, f"Analyze the video in this folder. Start by reading context_{mode}.md.", work)
    cost = log_usage(src, mode, args.model, res, time.time() - t0)
    text = (res.get("result") or "").strip()
    if not text:
        raise RuntimeError(f"no report returned ({res.get('subtype') or 'unknown'}). "
                           f"Raise --max-budget or check `claude` login. Est. spend ${cost:.2f}")
    res["_cost"] = cost
    return clean_dashes(text), res


def fill_gaps(work: Path, mode: str, args, src: str, session_id: str, missed: list[dict],
              prior_cost: float = 0.0) -> tuple[str, float]:
    """One cheap follow-up turn on the cached session: cover what the code audit says is missing."""
    t0 = time.time()
    items = "\n".join(f"- {m['item']} (first at {m['at']}): \"{m['context']}\"" for m in missed[:40])
    prompt = ("A code check found these items in the transcript that your report never mentions:\n"
              f"{items}\n\nWrite a section '## Addendum: missed details' covering each one that carries "
              "real information (what it is and what was said about it, with the timestamp). Skip filler "
              "words and false positives silently. Use web research only for tools you haven't verified yet. "
              "Output only that section.")
    cmd = claude_base_cmd(args.model, MODE_TOOLS[mode], 12, args.max_budget, persist=False)
    cmd += ["--resume", session_id]
    res = call_claude(cmd, prompt, work)
    # --resume reports the whole session's total, so log only this pass's share
    res["total_cost_usd"] = max(0.0, float(res.get("total_cost_usd") or 0) - prior_cost)
    cost = log_usage(src, mode, args.model, res, time.time() - t0, note="fill-gaps")
    return clean_dashes((res.get("result") or "").strip()), cost


# --------------------------------------------------------------------------- #
# 11. coverage audit (code, free): what's in the transcript but not in the report
# --------------------------------------------------------------------------- #
COMMON_CAPS = set("""I I'm I've I'll I'd Im Ive And But So Now Then Okay OK Ok Yes No Yeah Hey Hi Oh Well This That
These Those There Here What When Where Why How Who Which If Or The A An It It's Its We You Your They He She My
Our Their Just Like Also Because Let's Lets Don't Do Does Did Is Are Was Were Be Been Not All Some Any Every
One Two Three Four Five First Second Third Next Last Step Today Tomorrow Monday Tuesday Wednesday Thursday
Friday Saturday Sunday January February March April May June July August September October November
December Mr Mrs Ms Dr Go Get Make Take Use See Look Know Think Want Need Right Guys Everyone""".split())


def coverage_audit(tr: dict | None, report: str) -> list[dict]:
    if not tr:
        return []
    rep = report.lower().replace(",", "")
    found: dict[str, dict] = {}
    dom_re = re.compile(r"\b[\w-]+\.(?:com|ai|io|co|app|org|net|so|dev|me|xyz|gg|tv)\b", re.I)
    num_re = re.compile(r"\$?\d[\d,]*(?:\.\d+)?\s?(?:%|k\b|m\b|x\b|percent|dollars|bucks|hours?|minutes?|days?|"
                        r"weeks?|months?|years?|seconds?|followers|views|subscribers|leads|clients)?", re.I)
    for s in tr["segments"]:
        text = s["text"]
        for m in dom_re.finditer(text):
            found.setdefault(m.group(0).lower(), {"item": m.group(0), "at": ts(s["start"]), "context": text[:140]})
        for m in num_re.finditer(text):
            raw = m.group(0).strip()
            digits = re.sub(r"[^\d.]", "", raw)
            if not digits or (len(digits) == 1 and not re.search(r"[$%xkm]", raw, re.I)):
                continue  # "1", "2" alone are usually counting words
            found.setdefault("#" + raw.lower(), {"item": raw, "at": ts(s["start"]), "context": text[:140], "num": digits})
        words = re.findall(r"(?<![.!?]\s)(?<!^)\b([A-Z][a-zA-Z0-9]*(?:[-.][A-Za-z0-9]+)*|[a-z]+[A-Z][a-zA-Z]*|[A-Za-z]*\d[A-Za-z0-9]*)\b",
                           text.strip())
        for w in words:
            if w in COMMON_CAPS or w.isdigit() or len(w) < 3:
                continue
            found.setdefault(w.lower(), {"item": w, "at": ts(s["start"]), "context": text[:140]})
    missed = []
    seen = set()
    for key, v in found.items():
        if v["item"].lower() in seen:
            continue
        seen.add(v["item"].lower())
        needle = v.get("num") or v["item"].lower().replace(",", "")
        if needle.lower() not in rep:
            missed.append(v)
    return missed


def appendix(data: dict, tr: dict | None, work: Path, mode: str, missed: list[dict]) -> str:
    meta = data["meta"]
    a = ["\n\n---\n# Appendix (raw data, generated by code)\n",
         f"Source: {meta.get('source_url')}  \nFolder: `{work}`\n"]
    if missed:
        a.append(f"## Coverage audit: {len(missed)} transcript items not mentioned above\n"
                 "Automatic check, so expect some false positives.\n")
        a.extend(f"- **{m['item']}** [{m['at']}]: \"{m['context']}\"" for m in missed[:60])
        a.append("")
    elif tr and mode != "style":
        a.append("## Coverage audit\nEvery name, number and link in the transcript appears in the report.\n")
    a.append("## Caption / description (verbatim)\n```\n" + (meta.get("description_caption") or "(none)") + "\n```\n")
    if meta.get("links_in_caption"):
        a.append("## Links in caption\n" + "\n".join(f"- {u}" for u in meta["links_in_caption"]) + "\n")
    if tr:
        a.append(f"## Full transcript ({tr['engine']})\n")
        a.extend(f"**[{ts(s['start'])}]** {s['text']}  " for s in tr["segments"])
        a.append("")
    if data["top_comments"]:
        a.append("## Top comments\n")
        a.extend(f"- ({c['likes'] or 0} likes) **{c['author']}**{' [creator]' if c['by_creator'] else ''}: "
                 f"{c['text'].replace(chr(10), ' ')}" for c in data["top_comments"][:25])
    return "\n".join(a)


def basic_report(data: dict) -> str:
    meta, specs, pace, audio, speech = data["meta"], data["specs"], data["pacing"], data["audio"], data["speech"]
    rows = [("Creator", meta.get("creator")), ("Platform", meta.get("platform")),
            ("Posted", meta.get("upload_date")), ("Duration", ts(specs.get("duration_s"))),
            ("Format", f"{specs.get('width')}x{specs.get('height')} {specs.get('orientation')} @ {specs.get('fps')}fps"),
            ("Views", meta.get("views")), ("Likes", meta.get("likes")), ("Comments", meta.get("comments")),
            ("Engagement rate %", meta.get("engagement_rate_pct")), ("Cuts/min", pace.get("cuts_per_minute")),
            ("Avg shot (s)", pace.get("avg_shot_s")), ("WPM", speech.get("wpm_while_talking")),
            ("First word at (s)", speech.get("first_word_at_s")), ("Loudness (LUFS)", audio.get("integrated_lufs"))]
    t = "| Metric | Value |\n|---|---|\n" + "\n".join(f"| {k} | {v if v is not None else 'n/a'} |" for k, v in rows)
    return f"# {meta.get('title') or 'Video'}\n\n_Data-only report (--no-ai)._\n\n## Vitals\n{t}\n"


# --------------------------------------------------------------------------- #
# 12. pipeline
# --------------------------------------------------------------------------- #
INDEX = HOME_OUT / ".index.json"


def norm_url(src: str) -> str:
    s = src.strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})", s)
    if m:
        return "youtube:" + m.group(1)
    s = re.sub(r"[?#].*$", "", s).rstrip("/")
    s = re.sub(r"^https?://(www\.|m\.)?", "", s, flags=re.I)
    host, _, path = s.partition("/")
    return host.lower() + "/" + path  # shortcodes (IG, TikTok) are case-sensitive


def index_get(key: str) -> Path | None:
    try:
        p = Path(json.loads(INDEX.read_text()).get(key, ""))
        return p if p.name and (p / "data.json").exists() else None
    except Exception:
        return None


def index_put(key: str, folder: Path) -> None:
    try:
        d = json.loads(INDEX.read_text()) if INDEX.exists() else {}
    except Exception:
        d = {}
    d[key] = str(folder)
    INDEX.parent.mkdir(parents=True, exist_ok=True)
    INDEX.write_text(json.dumps(d, indent=1))


def prepare(src: str, args) -> tuple[Path, dict, dict | None]:
    """Download + all local analysis. Free (no Claude). Returns folder, data, transcript."""
    plat = detect_platform(src)
    out_root = (Path(args.out).expanduser() if args.out else HOME_OUT).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    work = out_root / f"_tmp_{int(time.time() * 1000)}"
    work.mkdir()

    if plat == "local":
        srcp = Path(src).expanduser().resolve()
        if not srcp.exists():
            raise FileNotFoundError(src)
        log(f"local file: {srcp.name}")
        video = work / ("video" + srcp.suffix.lower())
        long_video = False
        shutil.copy2(srcp, video)
        info = {"title": srcp.stem, "webpage_url": str(srcp)}
    else:
        pre = precheck(src, args.browser, use_cookies=not args.no_cookies, plat=plat)
        mins = (pre.get("duration") or 0) / 60
        if pre.get("duration") and mins > args.max_minutes and not args.long:
            shutil.rmtree(work, ignore_errors=True)
            raise RuntimeError(
                f"'{pre.get('title')}' is {mins:.0f} min, over the {args.max_minutes} min limit. Nothing downloaded.\n"
                f"    Run it anyway with --long (uses 720p, platform subtitles when available, deletes the video after)."
                f"\n    Or raise the limit: --max-minutes {int(mins) + 5}")
        long_video = mins > 20
        if long_video:
            log(f"{mins:.0f} min video: downloading at 720p to save disk", "dim")
        ev("stage", stage="download", label="Downloading")
        log(f"downloading ({plat}) {src}")
        want_comments = args.comments if args.comments is not None else plat in ("youtube", "youtube_short")
        try:
            video = download(src, work, plat, args.browser, want_comments, args.max_comments,
                             720 if long_video else 1080, known_cookies=pre.get("cookies"),
                             use_cookies=not args.no_cookies)
        except Exception:
            shutil.rmtree(work, ignore_errors=True)  # no empty _tmp folders left behind
            raise
        info = find_info(work)
    for th in work.glob("video*.jpg"):
        th.rename(work / "thumbnail.jpg")
        break

    date = info.get("upload_date") or dt.date.today().strftime("%Y%m%d")
    who = slug(info.get("uploader") or info.get("channel") or "", 20)
    title = info.get("title") or ""
    if not title or re.match(r"^(video|reel|post) by ", title, re.I):  # IG/FB give generic titles
        title = (info.get("description") or "").strip().split("\n")[0] or info.get("id") or "video"
    name = f"{date}_{plat}_{who + '_' if who != 'video' else ''}{slug(title)}"
    final = out_root / re.sub(r"_+", "_", name).strip("_")
    if final.exists():
        final = final.with_name(final.name + f"_{int(time.time())}")
    work.rename(final)
    work = final
    video = work / video.name
    log(f"folder: {work}", "dim")
    ev("folder", path=str(work))

    specs = probe(video)
    dur = specs["duration_s"]
    log(f"{ts(dur)} | {specs['width']}x{specs['height']} | {specs['fps']} fps | audio={specs['has_audio']}", "ok")
    ev("stage", stage="scan", label="Scanning frames, audio and transcript")
    log("scanning every frame (cuts, transitions, fades, freezes) + audio + transcript")
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        fut_vis = ex.submit(visual_scan, video, work, specs["fps"])
        fut_aud = ex.submit(audio_scan, video, dur) if specs["has_audio"] else None
        has_subs = any(work.glob("*.vtt"))
        skip_whisper = dur > 1200 and has_subs and not args.whisper
        if skip_whisper:
            log("over 20 min with platform subtitles: using those instead of Whisper (--whisper to force)", "dim")
        fut_tr = ex.submit(transcribe, video, work, args.whisper_model, args.lang, dur <= 1800) \
            if specs["has_audio"] and not args.no_transcribe and not skip_whisper else None
        vis = fut_vis.result()
        audio = fut_aud.result() if fut_aud else {"note": "no audio stream"}
        tr = None
        if fut_tr:
            try:
                tr = fut_tr.result()
            except Exception as e:
                log(f"transcription failed: {e}", "warn")
    if not tr:
        vtts = sorted(work.glob("*.vtt"), key=lambda p: ("orig" not in p.name, p.name))
        if vtts:
            tr = parse_vtt(vtts[0])
    if tr and tr.get("segments"):
        write_transcripts(tr, work)
    else:
        tr = None

    vdur = specs.get("video_duration_s") or dur
    cuts = find_cuts(vis["scores"], args.threshold)
    gradual = find_gradual(vis["coarse_scores"], cuts, vis["black_segments"])
    shots = build_shots(cuts, vdur)
    pace = pacing(shots, cuts, vdur)
    speech = speech_metrics(tr, dur)
    sheet = contact_sheet(video, work, vdur)
    log(f"{pace.get('total_cuts', 0)} cuts ({pace.get('cuts_per_minute')}/min), {len(gradual)} gradual candidates, "
        f"{len(vis['black_segments'])} black dips, {speech.get('word_count', 0)} words"
        f"{', contact sheet' if sheet else ''}", "ok")

    data = {"vidscope_version": VERSION, "source": src, "meta": meta_summary(info, plat, src), "specs": specs,
            "pacing": pace, "cuts": cuts, "gradual_candidates": gradual,
            "black_segments": vis["black_segments"], "freeze_segments": vis["freeze_segments"],
            "audio": audio, "speech": speech, "shots": shots, "top_comments": top_comments(info)}
    (work / "data.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    for f in work.glob("*.info.json"):
        f.rename(work / "metadata.json")
        break
    if plat != "local":
        index_put(norm_url(src), work)
    return work, data, tr


def analyze_mode(work: Path, data: dict, tr: dict | None, mode: str, args, src: str) -> Path:
    video = next((p for p in work.glob("video.*") if p.suffix in (".mp4", ".mkv", ".webm", ".mov")), None)
    folder = f"frames_{mode}"
    frames_file = work / f"{folder}.json"
    if frames_file.exists():
        frames = json.loads(frames_file.read_text())
    elif video:
        ev("stage", stage="frames", label=f"Picking frames ({mode})")
        vdur = data["specs"].get("video_duration_s") or data["specs"]["duration_s"]
        plan = plan_frames(vdur, data["cuts"], data["gradual_candidates"], args.max_frames,
                           data["specs"]["fps"], mode)
        frames = extract_frames(video, work, plan, args.frame_size or MODE_FRAME_SIZE[mode], folder)
        frames, dropped = dedup_frames(work, frames)
        frames_file.write_text(json.dumps(frames, indent=1))
        log(f"{len(frames)} frames for {mode} mode ({dropped} near-duplicates dropped)", "ok")
    else:
        raise RuntimeError("video.mp4 was deleted and no frames exist for this mode; rerun with --fresh")

    (work / f"context_{mode}.md").write_text(build_context(work, data, tr, frames, mode, args.focus))
    report_path = work / f"report-{mode}.md"
    missed: list[dict] = []
    if args.no_ai:
        report = basic_report(data)
    else:
        ev("stage", stage="claude", label=f"Claude is analyzing ({mode}, {len(frames)} frames)")
        log(f"Claude: {mode} mode, {len(frames)} frames, tools={MODE_TOOLS[mode]} (usually 1 to 5 min)")
        try:
            report, res = run_claude(work, mode, args, src)
            spent = res["_cost"]
            if mode != "style":
                missed = coverage_audit(tr, report)
                want_fill = args.fill_gaps if args.fill_gaps is not None else (mode == "info")
                if missed and want_fill and res.get("session_id") and len(missed) >= 3:
                    ev("stage", stage="gaps", label=f"Filling {len(missed)} missed details")
                    log(f"coverage audit: {len(missed)} transcript items missing, one follow-up pass", "warn")
                    add, c2 = fill_gaps(work, mode, args, src, res["session_id"], missed, prior_cost=spent)
                    spent += c2
                    if add:
                        report += "\n\n" + add
                        missed = coverage_audit(tr, report)
            log(f"estimated usage this run: ${spent:.2f} (logged to {USAGE_LOG})", "dim")
            ev("cost", usd=round(spent, 4), mode=mode)
        except Exception as e:
            log(str(e), "err")
            log(f"saved data-only report. Retry: vidscope --reanalyze {work} --mode {mode}", "warn")
            report = basic_report(data)
    report += appendix(data, tr, work, mode, missed)
    report_path.write_text(report)
    log(f"-> {report_path}", "ok")
    ev("report", path=str(report_path), mode=mode, folder=str(work))
    if args.open and sys.platform == "darwin":
        subprocess.run(["open", str(report_path)])
    return report_path


def load_existing(work: Path) -> tuple[dict, dict | None]:
    data = json.loads((work / "data.json").read_text())
    tr = json.loads((work / "transcript.json").read_text()) if (work / "transcript.json").exists() else None
    return data, tr


def handle(src: str, args) -> None:
    t0 = time.time()
    modes = ["style", "info"] if args.mode == "both" else [args.mode]
    cached = None if (args.fresh or detect_platform(src) == "local") else index_get(norm_url(src))
    if cached:
        log(f"already downloaded and scanned: {cached.name} (use --fresh to redo)", "dim")
        ev("folder", path=str(cached))
        work = cached
        data, tr = load_existing(work)
    else:
        work, data, tr = prepare(src, args)
    for mode in modes:
        existing = work / f"report-{mode}.md"
        if existing.exists() and not (args.fresh or args.focus or args.no_ai) and "Data-only report" not in existing.read_text()[:300]:
            log(f"{mode} report already exists, no new usage: {existing}", "ok")
            ev("report", path=str(existing), mode=mode, folder=str(work), cached=True)
            continue
        analyze_mode(work, data, tr, mode, args, src)
    vdur = data["specs"].get("duration_s") or 0
    if args.keep_video is False or (args.keep_video is None and vdur > 1200):
        if args.keep_video is None:
            log("deleted video.mp4 to save disk (over 20 min). --keep-video to keep it.", "dim")
        for v in work.glob("video.*"):
            if v.suffix in (".mp4", ".mkv", ".webm", ".mov"):
                v.unlink(missing_ok=True)
    log(f"done in {time.time() - t0:.0f}s  ({work})", "ok")
    ev("done", folder=str(work), seconds=round(time.time() - t0))


def update() -> None:
    log("updating yt-dlp (platforms change their sites constantly)")
    subprocess.run([sys.executable, "-m", "pip", "install", "-U", "--quiet",
                    "yt-dlp[default,curl-cffi]"], check=False)
    subprocess.run(ytdlp_cmd() + ["--version"])


def main() -> None:
    ap = argparse.ArgumentParser(
        prog="vidscope",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Teardown of a TikTok / IG / FB reel, YouTube Short or YouTube video.",
        epilog=textwrap.dedent("""\
            modes:
              style   how it's made and said: hook, beats, delivery, phrase bank, shot list,
                      transitions, edit recipe, replicate-it template. No web research (cheapest).
              info    everything it teaches: chunk-by-chunk extraction, steps, tools with
                      verified links, claims check, gaps, coverage check + automatic
                      gap-fill pass for anything the code audit finds missing.
              full    both in one report (default)
              both    style and info as two separate reports

            examples:
              vidscope "https://www.tiktok.com/@user/video/123" --mode style
              vidscope "https://youtu.be/xyz" --mode info
              vidscope "https://www.instagram.com/reel/ABC/" --focus "how the DM funnel works"
              vidscope ~/Movies/my_draft.mp4 --mode style --open
              vidscope url1 url2 url3 --mode info
              vidscope --reanalyze ~/vidscope/<folder> --mode style
              vidscope --usage          (runs and estimated spend this month / year)
              vidscope --update         (update yt-dlp when a site breaks)
            """))
    ap.add_argument("sources", nargs="*", help="video URL(s) or local file path(s)")
    ap.add_argument("-m", "--mode", choices=["full", "style", "info", "both"], default="full")
    ap.add_argument("--focus", help="extra question/angle answered first")
    ap.add_argument("--out", help=f"output root (default {HOME_OUT})")
    ap.add_argument("--model", default=os.environ.get("VIDSCOPE_MODEL", "sonnet"),
                    help="Claude model alias (default sonnet; opus = deeper but heavier on limits)")
    ap.add_argument("--max-budget", type=float, default=float(os.environ.get("VIDSCOPE_MAX_BUDGET", "2.0")),
                    help="hard stop per Claude call at this estimated USD spend (default 2.00)")
    ap.add_argument("--max-frames", type=int, default=90, help="max images per mode (default 90)")
    ap.add_argument("--frame-size", type=int, help="override frame long edge px (style 768, info 1280, full 1024)")
    ap.add_argument("--threshold", type=float, default=0.30, help="hard-cut threshold 0-1 (default 0.30)")
    ap.add_argument("--whisper-model", help="override Whisper model")
    ap.add_argument("--lang", help="force transcript language, e.g. en")
    ap.add_argument("--browser", default=DEFAULT_BROWSER,
                    help="browser that holds your Instagram/Facebook login (default: found automatically and remembered)")
    ap.add_argument("--no-cookies", action="store_true")
    ap.add_argument("--list-browsers", action="store_true", help="print the browsers and profiles vidscope can read (JSON)")
    ap.add_argument("--test-login", metavar="URL", help="check that vidscope can reach a link, and with which login (JSON)")
    ap.add_argument("--comments", dest="comments", action="store_true", default=None,
                    help="fetch comments (default: YouTube only)")
    ap.add_argument("--no-comments", dest="comments", action="store_false")
    ap.add_argument("--max-comments", type=int, default=150)
    ap.add_argument("--fill-gaps", dest="fill_gaps", action="store_true", default=None,
                    help="follow-up pass for items the audit finds missing (default: on in info mode)")
    ap.add_argument("--no-fill-gaps", dest="fill_gaps", action="store_false")
    ap.add_argument("--no-transcribe", action="store_true")
    ap.add_argument("--no-ai", action="store_true", help="local extraction only, zero Claude usage")
    ap.add_argument("--fresh", action="store_true", help="ignore cached download/report and redo")
    ap.add_argument("--keep-video", action=argparse.BooleanOptionalAction, default=None,
                    help="keep video.mp4 (default: keep if under 20 min)")
    ap.add_argument("--max-minutes", type=int, default=int(os.environ.get("VIDSCOPE_MAX_MINUTES", "45")),
                    help="refuse videos longer than this before downloading (default 45)")
    ap.add_argument("--long", action="store_true", help="allow videos over --max-minutes")
    ap.add_argument("--whisper", action="store_true", help="force Whisper even when platform subtitles exist")
    ap.add_argument("--open", action="store_true", help="open the report when done (macOS)")
    ap.add_argument("--reanalyze", metavar="FOLDER", help="run Claude again on an existing folder")
    ap.add_argument("--usage", action="store_true", help="show logged runs and estimated spend")
    ap.add_argument("--update", action="store_true", help="update yt-dlp")
    ap.add_argument("--version", action="version", version=f"vidscope {VERSION}")
    args = ap.parse_args()

    if args.update:
        return update()
    global JSON_MODE, EVENTS
    if args.list_browsers or args.test_login:
        JSON_MODE, EVENTS = True, False
    if args.list_browsers:
        print(json.dumps({"browsers": list_browsers(), "saved": saved_browser()}))
        return
    if args.test_login:
        print(json.dumps(test_login(args.test_login, args.browser)))
        return
    if args.usage:
        return show_usage()
    need("ffmpeg", "brew install ffmpeg")
    need("ffprobe", "brew install ffmpeg")
    if args.reanalyze:
        work = Path(args.reanalyze).expanduser().resolve()
        data, tr = load_existing(work)
        for mode in (["style", "info"] if args.mode == "both" else [args.mode]):
            analyze_mode(work, data, tr, mode, args, data.get("source") or str(work))
        return
    if not args.sources:
        ap.print_help()
        return
    failed = []
    for s in args.sources:
        try:
            handle(s, args)
        except KeyboardInterrupt:
            out_root = (Path(args.out).expanduser() if args.out else HOME_OUT).resolve()
            newest = max((p for p in out_root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, default=None)
            log("stopped.", "warn")
            if newest:
                log(f"partial folder (safe to delete): rm -rf \"{newest}\"", "dim")
            sys.stdout.flush()
            os._exit(130)  # kills background Whisper/ffmpeg threads immediately
        except Exception as e:
            log(f"{s}: {e}", "err")
            ev("error", msg=str(e))
            failed.append(s)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
