#!/usr/bin/env python3
"""
Story Studio: define characters, split a story into scenes, generate clips with Rapid Router,
add Kannada (or any language) narration, and stitch one final video.

  export RAPIDROUTER_API_KEY=sk-rr-...
  pip install -r requirements.txt        (ffmpeg + ffprobe must be installed)
  python3 story_studio.py                -> opens http://127.0.0.1:8765

Data lives in ~/StoryStudio (characters, settings, one JSON file + folder per story).

Optional environment variables:
  STUDIO_HOST, STUDIO_PORT        where the web page listens (default 127.0.0.1:8765)
  STUDIO_WORKERS                  how many scenes are generated at the same time (default 1)
  STUDIO_VIDEO_TIMEOUT            seconds to wait for one video before giving up (default 1200)
  STUDIO_NO_BROWSER=1             do not open the browser automatically
"""
import base64, glob, json, logging, logging.handlers, mimetypes, os, queue, re, shlex, shutil, statistics, subprocess, sys, threading, time, traceback, uuid, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote
import requests

BASE = "https://rapidrouter.ai/api"
KEY = os.environ.get("RAPIDROUTER_API_KEY", "").strip()
HOST = os.environ.get("STUDIO_HOST", "127.0.0.1")
PORT = int(os.environ.get("STUDIO_PORT", "8765"))
WORKERS = max(1, int(os.environ.get("STUDIO_WORKERS", "1")))
VIDEO_TIMEOUT = int(os.environ.get("STUDIO_VIDEO_TIMEOUT", "1200"))
MAX_BODY = 25 << 20
MAX_TAKES = 4
GUESS_VIDEO_SECONDS, GUESS_TTS_SECONDS = 150, 8  # used for estimates until the studio has timed real clips
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
ROOT = os.path.expanduser("~/StoryStudio")
PROJ = os.path.join(ROOT, "projects")
CHARS, SETS = os.path.join(ROOT, "characters.json"), os.path.join(ROOT, "settings.json")
STATS = os.path.join(ROOT, "stats.json")  # measured generation times, used for estimates
os.makedirs(PROJ, exist_ok=True)
DEFAULT_SETTINGS = {"video_model": "fastvideo/fastwan-qad-fp8-1.3b", "video_extra": "{}",
                    "tts_model": "sarvam/bulbul-v3", "voice": "ritu", "language": "kn-IN",
                    "chat_model": "google/gemini-flash-latest",
                    "image_model": "black-forest-labs/flux.1-kontext-dev",
                    "cost_video": "", "cost_tts": "", "cost_unit": "credits",
                    "enhance_prompt": ("Turn this into a beautiful, sharp, high-resolution cinematic devotional photograph of the same "
                                       "sacred stone idol and shrine. Keep the idol, its shape and face, the ornate arch, the garlands and the lamp "
                                       "exactly the same. Improve it with soft warm golden light, rich natural colors, fine detail, a clean "
                                       "uncluttered background and gentle depth of field. Remove stray people and clutter. No text.")}
DEFAULT_STYLE = "Cinematic, warm golden light, traditional Indian devotional painting style, rich colors, smooth slow camera movement"
LOG, LOCK, JOBS = [], threading.Lock(), queue.Queue()
FLOCK = threading.RLock()  # serialises file writes
MODELS = {"video": [], "tts": [], "error": ""}

# ---- job tracking: one entry per (project, scene). This is what stops duplicate work. ----
STAT, SLOCK = {}, threading.RLock()
CANCEL = set()
ACTIVE = ("queued", "running")
STITCH = "__stitch__"
ENHANCING, ELOCK = set(), threading.Lock()
MLOCK, ULOCK = threading.RLock(), threading.RLock()  # clip metadata, usage ledger


class UserError(Exception):
    """Something the user can fix (bad input, missing setup). Shown as-is, never retried."""
    code = 400


class NotFound(UserError):
    code = 404


class Conflict(UserError):
    """The request is fine but clashes with work already in progress."""
    code = 409


class Cancelled(Exception):
    pass


class ApiError(RuntimeError):
    def __init__(self, msg, retryable=False):
        super().__init__(msg)
        self.retryable = retryable


# ------------------------------------------------------------------ files

def jload(p, d):
    """Read JSON. A missing file gives the default; a damaged file is set aside (not overwritten) and logged."""
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return d
    except ValueError:
        try:
            bad = f"{p}.damaged-{int(time.time())}"
            os.replace(p, bad)
            log(f"✗ {os.path.basename(p)} could not be read, so it was moved to {bad}")
        except OSError:
            pass
        return d
    except OSError as e:
        log(f"✗ Could not read {os.path.basename(p)}: {e}")
        return d


def jsave(p, o):
    """Write JSON atomically so a crash can never leave a half-written file."""
    tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
    with FLOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(o, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


def write_bytes(path, data):
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


LOGFILE = os.path.join(ROOT, "studio.log")
FILELOG = logging.getLogger("studio")
FILELOG.setLevel(logging.DEBUG)
FILELOG.propagate = False
try:
    _h = logging.handlers.RotatingFileHandler(LOGFILE, maxBytes=1 << 20, backupCount=3, encoding="utf-8")
    _h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    FILELOG.addHandler(_h)
except OSError:
    pass  # logging to a file is a help, never a reason to stop


def dlog(m):
    """Full detail, written to studio.log only (not shown in the page)."""
    FILELOG.debug(str(m))


def log(m):
    m = str(m)
    dlog(m)
    if len(m) > 500:
        m = m[:500] + f"… [{len(m)} characters, shortened]"
    with LOCK:
        LOG.append(m)
        del LOG[:-300]
    print(m, flush=True)


def build_info():
    """Which code is actually running. Python reads the file once, so a studio left open keeps the old code."""
    here = os.path.abspath(__file__)
    info = {"file": here, "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(here))),
            "python": sys.version.split()[0], "commit": "unknown", "ffmpeg": "not found", "logfile": LOGFILE}
    try:
        info["commit"] = subprocess.run(["git", "-C", os.path.dirname(here), "rev-parse", "--short", "HEAD"], capture_output=True,
                                        text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        pass
    try:
        info["ffmpeg"] = (shutil.which("ffmpeg") or "not found") + " | " + subprocess.run(
            ["ffmpeg", "-version"], capture_output=True, text=True, timeout=10).stdout.splitlines()[0]
    except Exception:
        pass
    needle = '"-filter_complex' + '_script"'  # split so this line does not match itself
    with open(here, encoding="utf-8") as f:
        info["uses_filter_complex_script"] = needle in f.read()
    return info


def safe(name):
    return re.sub(r"[^\w\- ]", "", str(name or "")).strip() or "story"


def cid(k):
    return re.sub(r"[^\w\-]+", "_", str(k)).strip("_").lower() or "character"


def new_id():
    return "s" + uuid.uuid4().hex[:8]


def ppath(name):
    return os.path.join(PROJ, safe(name) + ".json")


def cdir(name):
    return os.path.join(PROJ, safe(name), "clips")


def pdir(name):
    d = cdir(name)
    os.makedirs(d, exist_ok=True)
    return d


def get_project(name):
    p = jload(ppath(name), None)
    if not isinstance(p, dict):
        raise NotFound(f"The story '{safe(name)}' was not found. Save it first, then try again.")
    p.setdefault("scenes", [])
    return p


def seed():
    """First run: import characters.json and stories/*.json from the current folder, if present."""
    if not os.path.exists(CHARS):
        lib = jload("characters.json", None)
        jsave(CHARS, {k: {"name": k.replace("_", " ").title(), "description": v["description"]}
                      for k, v in (lib or {}).get("characters", {}).items()})
    if not os.path.exists(SETS):
        jsave(SETS, DEFAULT_SETTINGS)
    if not glob.glob(os.path.join(PROJ, "*.json")):
        lib = jload("characters.json", {})
        for f in glob.glob("stories/*.json"):
            s = jload(f, {})
            name = os.path.splitext(os.path.basename(f))[0]
            scenes = [{"id": f"s{i+1}", "name": x["name"], "characters": x["characters"],
                       "action": x["action"], "narration": x["narration"]} for i, x in enumerate(s.get("scenes", []))]
            jsave(os.path.join(PROJ, name + ".json"), {"name": name, "style": lib.get("style", DEFAULT_STYLE), "story": "", "scenes": scenes})


def new_project(name):
    return {"name": safe(name), "style": DEFAULT_STYLE, "story": "", "scenes": []}


def clean_project(p):
    """Check and tidy a story coming from the browser or a file, so bad data never reaches the generators."""
    if not isinstance(p, dict):
        raise UserError("The story data is not valid.")
    seen, scenes = set(), []
    for i, x in enumerate(p.get("scenes") or []):
        if not isinstance(x, dict):
            continue
        sid = str(x.get("id") or "")
        if not re.fullmatch(r"[\w\-]+", sid) or sid in seen:
            sid = new_id()
        seen.add(sid)
        chars = x.get("characters")
        try:
            takes = max(1, min(MAX_TAKES, int(x.get("takes") or 1)))
        except (TypeError, ValueError):
            takes = 1
        scenes.append({**x, "id": sid, "takes": takes, "extra": str(x.get("extra") or ""), "negative": str(x.get("negative") or ""),
                       "prompt_override": str(x.get("prompt_override") or ""), "name": str(x.get("name") or f"scene{i+1}"),
                       "characters": [str(c) for c in chars] if isinstance(chars, list) else [],
                       "action": str(x.get("action") or ""), "narration": str(x.get("narration") or "")})
    return {**p, "name": safe(p.get("name")), "style": str(p.get("style") or ""), "story": str(p.get("story") or ""), "scenes": scenes}


def clean_settings(s):
    if not isinstance(s, dict):
        raise UserError("The settings are not valid.")
    try:
        ok = isinstance(json.loads(s.get("video_extra") or "{}"), dict)
    except ValueError:
        ok = False
    if not ok:
        raise UserError('"Extra video fields" must be a JSON object such as {} (curly braces, with "name": value pairs inside).')
    for k, label in (("cost_video", "Cost per video"), ("cost_tts", "Cost per narration")):
        try:
            if str(s.get(k) or "").strip() and float(s[k]) < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise UserError(f"{label} must be a number such as 2.5 (or leave it empty).")
    return s


def clean_characters(c):
    if not isinstance(c, dict):
        raise UserError("The character list is not valid.")
    return {str(k): {"name": str((v or {}).get("name") or k), "description": str((v or {}).get("description") or "")}
            for k, v in c.items() if isinstance(v, dict)}


# ------------------------------------------------------------------ Rapid Router

def call(method, path, body=None, timeout=120, retries=0):
    """One API call. Network trouble, 429 and 5xx are retried when `retries` allows; everything else fails fast."""
    if not KEY:
        raise ApiError("RAPIDROUTER_API_KEY is not set. Export it in the terminal and restart the studio.")
    for n in range(retries + 1):
        try:
            return call_once(method, path, body, timeout)
        except ApiError as e:
            if not e.retryable or n == retries:
                raise
            time.sleep(min(2 ** (n + 1), 20))


def call_once(method, path, body, timeout):
    try:
        r = requests.request(method, BASE + path, timeout=timeout, json=body,
                             headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    except requests.Timeout:
        raise ApiError("Rapid Router did not answer in time.", True)
    except requests.ConnectionError:
        raise ApiError("Cannot reach Rapid Router. Check your internet connection.", True)
    except requests.RequestException as e:
        raise ApiError(f"Network problem: {e}", True)
    try:
        j = r.json()
    except ValueError:
        if r.status_code >= 400:
            raise ApiError(f"Rapid Router returned HTTP {r.status_code}.", r.status_code >= 500 or r.status_code in (408, 425, 429))
        raise ApiError("Rapid Router sent a reply that is not JSON.", True)
    if r.status_code >= 400 or (isinstance(j, dict) and j.get("ok") is False):
        msg = j.get("error", j) if isinstance(j, dict) else j
        if r.status_code in (401, 403):
            msg = f"{msg} (check that RAPIDROUTER_API_KEY is correct and has access)"
        raise ApiError(f"{r.status_code}: {msg}", r.status_code >= 500 or r.status_code in (408, 425, 429))
    return j.get("data", j) if isinstance(j, dict) else j


def load_models():
    if not KEY:
        MODELS["error"] = "Could not load model lists: RAPIDROUTER_API_KEY is not set."
        return
    try:
        d = call("GET", "/v1/media/models", timeout=30, retries=1)
        d = d.get("data", d) if isinstance(d, dict) else d
        MODELS["video"] = sorted(m["id"] for m in d if m.get("kind") == "video")
        MODELS["tts"] = sorted(m["id"] for m in d if m.get("kind") == "tts")
        MODELS["error"] = ""
    except Exception as e:
        MODELS["error"] = f"Could not load model lists: {e}"


def require_ready(need_key=True, need_ffmpeg=True):
    if need_key and not KEY:
        raise UserError("RAPIDROUTER_API_KEY is not set. Export it in the terminal where you started the studio, then restart it.")
    if need_ffmpeg and not HAS_FFMPEG:
        raise UserError("ffmpeg and ffprobe are not installed (or not on your PATH). Install ffmpeg, then restart the studio.")


# ------------------------------------------------------------------ job status

def set_stat(key, **kw):
    with SLOCK:
        STAT.setdefault(key, {}).update(kw, t=time.time())


def is_active(key):
    with SLOCK:
        return STAT.get(key, {}).get("state") in ACTIVE


def any_active(pname=None):
    with SLOCK:
        return any(v.get("state") in ACTIVE for (pn, _), v in STAT.items() if pname is None or pn == pname)


def check_cancel(key):
    if key in CANCEL:
        raise Cancelled()


def sleep_c(secs, key):
    """Sleep, but wake quickly if the user cancels."""
    end = time.time() + secs
    while time.time() < end:
        check_cancel(key)
        time.sleep(0.5)


def why(e):
    if isinstance(e, subprocess.CalledProcessError):
        return f"ffmpeg exited with code {e.returncode}: " + (e.stderr or b"").decode(errors="ignore").strip()[-300:] + f" (full details: {LOGFILE})"
    return str(e) or e.__class__.__name__


def retryable(e):
    if isinstance(e, ApiError):
        return e.retryable
    return not isinstance(e, (UserError, TimeoutError))


def claim(key):
    """A queued job may only start once, and never if it was cancelled or duplicated while waiting."""
    with SLOCK:
        s = STAT.get(key)
        if not s or s.get("state") != "queued":
            return False
        CANCEL.discard(key)
        s.update(state="running", stage="starting", error="", attempt=1, t=time.time())
        return True


def run_job(key, fn, tries):
    if not claim(key):
        return
    label = STAT[key].get("label") or key[1]
    try:
        for attempt in range(1, tries + 1):
            set_stat(key, attempt=attempt)
            try:
                fn(attempt)
                set_stat(key, state="done", stage="", error="")
                return
            except Cancelled:
                raise
            except Exception as e:
                if attempt == tries or not retryable(e):
                    raise
                wait = 10 * attempt
                log(f"… {label}: problem ({why(e)[:150]}), trying again in {wait} seconds")
                set_stat(key, stage="retrying")
                sleep_c(wait, key)
    except Cancelled:
        set_stat(key, state="cancelled", stage="", error="")
        log(f"■ {label}: cancelled")
    except Exception as e:
        set_stat(key, state="failed", stage="", error=why(e)[:400])
        log(f"✗ {label} failed: {why(e)}")
        if not isinstance(e, (UserError, ApiError, subprocess.CalledProcessError, requests.RequestException, TimeoutError)):
            log(traceback.format_exc()[-800:])
    finally:
        CANCEL.discard(key)


def enqueue(pname, ids, force):
    """Queue scenes, skipping any that are already queued, running or finished. Never raises for duplicates."""
    pname = safe(pname)
    p = get_project(pname)
    names = {s["id"]: s.get("name") or s["id"] for s in p["scenes"]}
    byid = {s["id"]: s for s in p["scenes"]}
    queued, skipped = [], []
    with SLOCK:
        for sid in ids:
            key = (pname, sid)
            if sid not in names:
                skipped.append({"id": sid, "reason": "missing"})
            elif STAT.get(key, {}).get("state") in ACTIVE:
                skipped.append({"id": sid, "reason": "active"})
            elif not force and scene_done(cdir(pname), byid[sid]):
                skipped.append({"id": sid, "reason": "done"})
            else:
                STAT[key] = {"state": "queued", "stage": "", "error": "", "attempt": 0, "label": names[sid], "t": time.time()}
                queued.append(sid)
    for sid in queued:
        JOBS.put((run_scene_job, (pname, sid, force)))
    if queued:
        log(f"+ Queued {len(queued)} scene(s)")
    return {"queued": queued, "skipped": skipped}


def cancel(pname, sid=None):
    pname, n = safe(pname), 0
    with SLOCK:
        for (pn, s), st in STAT.items():
            if pn != pname or (sid and s != sid):
                continue
            if st.get("state") == "queued":
                st.update(state="cancelled", stage="", error="")
                n += 1
            elif st.get("state") == "running" and s != STITCH:  # joining runs in ffmpeg and cannot be interrupted
                CANCEL.add((pn, s))
                st["stage"] = "cancelling"
                n += 1
    if n:
        log(f"■ Cancel requested for {n} scene(s). A video already sent to the service keeps its saved job, so Generate resumes it.")
    return n


def worker():
    while True:
        fn, args = JOBS.get()
        try:
            fn(*args)
        except BaseException:  # a worker must never die
            log("✗ Unexpected error: " + traceback.format_exc()[-600:])
        finally:
            JOBS.task_done()
            if not any_active():
                log("— idle —")


# ------------------------------------------------------------------ generation

def prompt_for(scene, chars, style):
    """The exact text sent to the video model. A custom prompt on the scene replaces the automatic one."""
    custom = str(scene.get("prompt_override") or "").strip()
    if custom:
        return custom
    who = " ".join(chars[c]["description"].rstrip(".") + "." for c in scene.get("characters", []) if c in chars)
    extra, avoid = str(scene.get("extra") or "").strip(), str(scene.get("negative") or "").strip()
    action = str(scene.get("action") or "").strip()
    if action and action[-1] not in ".!?":
        action += "."
    parts = [f"{style.rstrip('.')}." if style.strip() else "", who, action,
             f"{extra.rstrip('.')}." if extra else "",
             "The characters look exactly the same as described." if who else "",
             "No text, no subtitles, no watermark.",
             f"Avoid: {avoid.rstrip('.')}." if avoid else ""]
    return " ".join(x for x in parts if x)


def preview(scene, chars, style):
    if scene.get("image"):
        return {"prompt": "", "note": "This scene uses a photo, so no video prompt is sent."}
    prompt = prompt_for(scene, chars, style)
    if str(scene.get("prompt_override") or "").strip():
        note = "Custom prompt: the style, character looks and extra details above are not added."
    else:
        note = f"{len(prompt.split())} words"
    return {"prompt": prompt, "note": note}


def save_video(video, path):
    """The gateway may return a web link, a provider object, or the video itself as a data: URL."""
    if isinstance(video, dict):
        video = video.get("url") or video.get("video_url") or video.get("uri") or ""
    if not isinstance(video, str) or not video:
        raise ApiError("The model finished but returned no video data.", True)
    tmp = path + ".part"
    if video.startswith("data:"):
        write_bytes(path, base64.b64decode(video.split(",", 1)[1]))
        return
    try:
        with requests.get(video, stream=True, timeout=300) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for c in r.iter_content(1 << 20):
                    f.write(c)
        os.replace(tmp, path)
    except requests.RequestException as e:
        raise ApiError(f"Could not download the finished video: {e}", True)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def gen_video(prompt, st, path, key=None, pname=None):
    job = path + ".job"  # remembers a paid job so an interrupted run never pays twice
    vid = video = b64 = paid_at = None
    if os.path.exists(job):
        with open(job) as f:
            vid = f.read().strip() or None
        if vid:
            try:
                s = call("POST", "/v1/videos/generations/status", {"id": vid}, timeout=60, retries=2)
                if s.get("status") == "done":
                    video, b64 = s.get("video"), s.get("video_b64")
                elif s.get("status") != "processing":
                    vid = None
            except ApiError:
                vid = None
    if not vid:
        try:
            extra = json.loads(st.get("video_extra") or "{}")
            assert isinstance(extra, dict)
        except (ValueError, AssertionError):
            raise UserError('"Extra video fields" is not a valid JSON object. Fix it under Models and voice.')
        d = call("POST", "/v1/videos/generations", {"model": st["video_model"], "prompt": prompt, **extra})
        vid = d.get("id") if isinstance(d, dict) else None
        if not vid:
            raise ApiError("The video service did not return a job id.", True)
        paid_at = time.time()  # a new job was created, so this one costs money
        if pname:
            count_usage(pname, "video")
        with open(job, "w") as f:
            f.write(vid)
        if d.get("status") == "done":
            video, b64 = d.get("video"), d.get("video_b64")
    started = time.time()
    while not (video or b64):
        if key:
            check_cancel(key)
        if time.time() - started > VIDEO_TIMEOUT:
            raise TimeoutError(f"The video is still processing after {VIDEO_TIMEOUT // 60} minutes. The job is saved, so click Generate later to keep waiting for it.")
        sleep_c(5, key) if key else time.sleep(5)
        s = call("POST", "/v1/videos/generations/status", {"id": vid}, timeout=60, retries=3)
        status = s.get("status")
        if status in ("failed", "expired"):
            if os.path.exists(job):
                os.remove(job)
            raise ApiError(f"video job {status}: {str(s)[:200]}", True)
        if status == "done":
            video, b64 = s.get("video"), s.get("video_b64")
    if b64:
        write_bytes(path, base64.b64decode(b64))
    else:
        save_video(video, path)
    if os.path.exists(job):
        os.remove(job)
    if paid_at:
        add_time("video", st.get("video_model", ""), time.time() - paid_at)


def run_ffmpeg(cmd, what):
    """Run ffmpeg, recording the exact command and, on failure, everything it printed."""
    dlog(f"RUN [{what}] {shlex.join(cmd)}")
    t0 = time.time()
    try:
        r = subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"").decode(errors="ignore")
        dlog(f"FAILED [{what}] exit code {e.returncode} after {time.time() - t0:.1f}s\n--- ffmpeg output ---\n{err}\n--- end ---")
        log(f"✗ ffmpeg failed while {what} (exit code {e.returncode}). Last lines: {err.strip()[-300:]}")
        raise
    except OSError as e:
        dlog(f"FAILED [{what}] could not start ffmpeg: {e}")
        raise UserError(f"Could not start ffmpeg while {what}: {e}")
    dlog(f"OK [{what}] in {time.time() - t0:.1f}s")
    return r


def duration(p):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                          "-of", "default=nw=1:nk=1", p]).decode().strip())


def merge(video, audio, out):
    loop = duration(video) < duration(audio)  # loop short clips; otherwise pad audio with silence
    run_ffmpeg(["ffmpeg", "-y", *(["-stream_loop", "-1"] if loop else []), "-i", video, "-i", audio,
                    "-map", "0:v:0", "-map", "1:a:0", *([] if loop else ["-af", "apad"]), "-shortest",
                    "-vf", "scale=1280:720:force_original_aspect_ratio=decrease:flags=lanczos,"
                           "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1",
                    "-r", "24", "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "2", out],
               "joining a clip with its narration")


def kenburns(img, audio, out):
    """Slow zoom over a still photo (blurred fill behind it) for the length of the narration."""
    fc = ("[0:v]split=2[a][b];[a]scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,gblur=sigma=30[bg];"
          "[b]scale=-2:640:flags=lanczos[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,"
          "zoompan=z='min(zoom+0.0008,1.18)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1280x720:fps=24,format=yuv420p[v]")
    run_ffmpeg(["ffmpeg", "-y", "-loop", "1", "-framerate", "24", "-i", img, "-i", audio, "-filter_complex", fc,
                    "-map", "[v]", "-map", "1:a:0", "-t", f"{duration(audio) + 0.6:.2f}",
                    "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-ar", "44100", "-ac", "2", out], "animating a photo")


def enhance(pname, name, model, prompt):
    """Send a reference photo to an image-edit model and save the result next to it in refs/."""
    if not model or not str(prompt or "").strip():
        raise UserError("Set the image model and the beautify instructions first.")
    refs = os.path.join(PROJ, safe(pname), "refs")
    src = os.path.join(refs, os.path.basename(str(name or "")))
    if not os.path.isfile(src):
        raise UserError(f"Photo not found: {src}")
    lock_key = (safe(pname), os.path.basename(src))
    with ELOCK:
        if lock_key in ENHANCING:
            raise Conflict("This photo is already being beautified. Please wait for it to finish.")
        ENHANCING.add(lock_key)
    try:
        mime = mimetypes.guess_type(src)[0] or "image/png"
        with open(src, "rb") as f:
            url = f"data:{mime};base64," + base64.b64encode(f.read()).decode()
        d = call("POST", "/v1/images/edits", {"model": model, "prompt": prompt, "image": url}, timeout=300, retries=1)
        try:
            item = d["data"][0]
        except (KeyError, IndexError, TypeError):
            raise ApiError("The image model returned no picture.")
        stem = re.sub(r"_ai\d+$", "", os.path.splitext(os.path.basename(name))[0])
        n = 1
        while os.path.exists(os.path.join(refs, f"{stem}_ai{n}.png")):
            n += 1
        out = f"{stem}_ai{n}.png"
        if item.get("b64_json"):
            write_bytes(os.path.join(refs, out), base64.b64decode(item["b64_json"]))
        else:
            try:
                r = requests.get(item["url"], timeout=120)
                r.raise_for_status()
            except (requests.RequestException, KeyError) as e:
                raise ApiError(f"Could not download the beautified photo: {e}", True)
            write_bytes(os.path.join(refs, out), r.content)
        return out
    finally:
        with ELOCK:
            ENHANCING.discard(lock_key)


# ------------------------------------------------------------------ takes (several versions of one scene)

def final_path(d, sid):
    return os.path.join(d, f"{sid}_final.mp4")


def take_path(d, sid, n):
    return os.path.join(d, f"{sid}_take{n}.mp4")


def raw_path(d, sid, n):  # take 1 keeps the original name, so clips made before takes existed still work
    return os.path.join(d, f"{sid}.mp4" if n == 1 else f"{sid}.t{n}.mp4")


def want_takes(sc):
    return 1 if sc.get("image") else max(1, min(MAX_TAKES, int(sc.get("takes") or 1)))


def take_numbers(d, sid):
    out = []
    for f in glob.glob(os.path.join(glob.escape(d), glob.escape(sid) + "_take*.mp4")):
        m = re.fullmatch(re.escape(sid) + r"_take(\d+)\.mp4", os.path.basename(f))
        if m:
            out.append(int(m.group(1)))
    return sorted(out)


def have_takes(d, sid):
    got = take_numbers(d, sid)
    return got or ([1] if os.path.exists(final_path(d, sid)) else [])  # a clip from before takes counts as take 1


def scene_done(d, sc):
    if not os.path.exists(final_path(d, sc["id"])):
        return False
    return bool(sc.get("image")) or len(have_takes(d, sc["id"])) >= want_takes(sc)


def meta_get(d, sid):
    m = jload(os.path.join(d, f"{sid}.meta.json"), {})
    return m if isinstance(m, dict) else {}


def meta_set(d, sid, fn):
    with MLOCK:
        m = meta_get(d, sid)
        m.setdefault("takes", {})
        fn(m)
        jsave(os.path.join(d, f"{sid}.meta.json"), m)


def copy_atomic(src, dst):
    tmp = dst + ".tmp.mp4"
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def select_take(d, sid, n):
    """The chosen take is copied to <scene>_final.mp4, which is what the final video joins."""
    copy_atomic(take_path(d, sid, n), final_path(d, sid))
    meta_set(d, sid, lambda m: m.update(selected=n))


def adopt_legacy(d, sid):
    """A clip made before takes existed becomes take 1, so it can be compared with new takes."""
    if os.path.exists(final_path(d, sid)) and not take_numbers(d, sid):
        copy_atomic(final_path(d, sid), take_path(d, sid, 1))
        meta_set(d, sid, lambda m: (m["takes"].setdefault("1", {"prompt": "(made before prompts were recorded)"}), m.update(selected=1)))


def pick_take(pname, sid, n):
    pname = safe(pname)
    p = get_project(pname)
    if not any(s.get("id") == sid for s in p["scenes"]):
        raise NotFound("That scene was not found.")
    d = cdir(pname)
    with SLOCK:
        if is_active((pname, sid)) or is_active((pname, STITCH)):
            raise Conflict("Wait for the current generation or the final video to finish, then choose a take.")
        adopt_legacy(d, sid)
        if n not in take_numbers(d, sid):
            raise NotFound(f"Take {n} does not exist for this scene.")
        select_take(d, sid, n)
    log(f"✓ Take {n} chosen for {next(s.get('name') or sid for s in p['scenes'] if s.get('id') == sid)}")


# ------------------------------------------------------------------ cost and time

def num(x):
    try:
        return max(0.0, float(x))
    except (TypeError, ValueError):
        return 0.0


def count_usage(pname, kind):
    with ULOCK:
        f = os.path.join(PROJ, safe(pname), "usage.json")
        os.makedirs(os.path.dirname(f), exist_ok=True)
        u = jload(f, {})
        k = "videos" if kind == "video" else "narrations"
        u[k] = int(u.get(k, 0)) + 1
        jsave(f, u)


def add_time(kind, model, seconds):
    with ULOCK:
        stats = jload(STATS, {})
        lst = stats.setdefault(f"{kind}:{model}", [])
        lst.append(round(seconds, 1))
        del lst[:-20]
        jsave(STATS, stats)


def avg_time(kind, model):
    lst = jload(STATS, {}).get(f"{kind}:{model}") or []
    if lst:
        return statistics.median(lst), len(lst)
    return (GUESS_VIDEO_SECONDS if kind == "video" else GUESS_TTS_SECONDS), 0


def estimate(pname, p, st, ids, force):
    """What a Generate (or Redo) would cost and how long it would take, before you click."""
    d, videos, narrations, scenes = cdir(pname), 0, 0, 0
    for sc in p["scenes"]:
        if sc["id"] not in ids or is_active((pname, sc["id"])):
            continue
        if scene_done(d, sc) and not force:
            continue
        scenes += 1
        sid, img = sc["id"], bool(sc.get("image"))
        if not img:
            have = set(take_numbers(d, sid)) or ({1} if os.path.exists(final_path(d, sid)) else set())
            for n in range(1, want_takes(sc) + 1):
                if force:
                    videos += 1
                elif n not in have and not os.path.exists(raw_path(d, sid, n)) and not os.path.exists(raw_path(d, sid, n) + ".job"):
                    videos += 1  # a saved job or finished download is resumed for free
        if force or not os.path.exists(os.path.join(d, f"{sid}.audio")):
            narrations += 1
    cv, ct = num(st.get("cost_video")), num(st.get("cost_tts"))
    tv, nv = avg_time("video", st.get("video_model", ""))
    tt, _ = avg_time("tts", st.get("tts_model", ""))
    seconds = (videos * tv + narrations * tt) / max(1, min(WORKERS, scenes))
    return {"scenes": scenes, "videos": videos, "narrations": narrations, "seconds": int(seconds), "measured": nv,
            "credits": round(videos * cv + narrations * ct, 2) if (cv or ct) else None,
            "unit": st.get("cost_unit") or "credits"}


def usage_summary(pname):
    st = {**DEFAULT_SETTINGS, **jload(SETS, {})}
    u = jload(os.path.join(PROJ, safe(pname), "usage.json"), {})
    v, t = int(u.get("videos", 0)), int(u.get("narrations", 0))
    cv, ct = num(st.get("cost_video")), num(st.get("cost_tts"))
    return {"videos": v, "narrations": t, "credits": round(v * cv + t * ct, 2) if (cv or ct) else None, "unit": st.get("cost_unit") or "credits"}


def make_scene(pname, sid, force):
    key = (pname, sid)
    st = {**DEFAULT_SETTINGS, **jload(SETS, {})}
    chars, p = jload(CHARS, {}), get_project(pname)
    sc = next((s for s in p["scenes"] if s.get("id") == sid), None)
    if not sc:
        raise UserError("This scene no longer exists. It may have been removed.")
    label = sc.get("name") or sid
    d = pdir(pname)
    aud, fin = os.path.join(d, f"{sid}.audio"), final_path(d, sid)
    if force:  # Redo: throw away every take and start clean
        e = glob.escape
        for pat in (f"{e(sid)}.mp4", f"{e(sid)}.mp4.job", f"{e(sid)}.t*.mp4", f"{e(sid)}.t*.mp4.job", f"{e(sid)}_take*.mp4",
                    f"{e(sid)}.audio", f"{e(sid)}_final.mp4", f"{e(sid)}.meta.json"):
            for f in glob.glob(os.path.join(glob.escape(d), pat)):
                os.remove(f)
    img = sc.get("image")
    if img and not os.path.isabs(img):
        img = os.path.join(os.path.dirname(d), "refs", img)
    if img and not os.path.exists(img):
        raise UserError(f"{label}: photo not found at {img}")
    if not img and not str(sc.get("action", "")).strip() and not str(sc.get("prompt_override", "")).strip():
        raise UserError(f"{label}: 'What happens' is empty. Describe the scene, or give it a photo.")
    if not str(sc.get("narration", "")).strip():
        raise UserError(f"{label}: the narration is empty.")
    if not img:
        adopt_legacy(d, sid)
    want = want_takes(sc)
    if scene_done(d, sc):
        return log(f"• {label}: already done (use Redo to regenerate)")
    check_cancel(key)

    def ensure_audio():  # one narration is shared by every take, and made first so a voice problem fails before any video is paid for
        if os.path.exists(aud):
            return
        set_stat(key, stage="narration")
        log(f"… {label}: generating narration")
        body = {"model": st["tts_model"], "input": sc["narration"], "language": st["language"]}
        if st.get("voice"):
            body["voice"] = st["voice"]
        t0 = time.time()
        resp = call("POST", "/v1/audio/speech", body, retries=2)
        if not isinstance(resp, dict) or not resp.get("audio"):
            raise ApiError("The narration service returned no audio.", True)
        write_bytes(aud, base64.b64decode(resp["audio"]))
        count_usage(pname, "tts")
        add_time("tts", st["tts_model"], time.time() - t0)

    def assemble(src, out, photo):
        tmp = out + ".tmp.mp4"  # build aside, then rename, so a half-made clip never counts as finished
        try:
            kenburns(photo, aud, tmp) if photo else merge(src, aud, tmp)
            os.replace(tmp, out)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    if img:  # a photo has nothing random in it, so there is only ever one version
        ensure_audio()
        check_cancel(key)
        set_stat(key, stage="assembling")
        assemble(None, fin, img)
        log(f"✓ {label}: done")
        return
    prompt = prompt_for(sc, chars, p.get("style", ""))
    have = set(take_numbers(d, sid))
    for n in range(1, want + 1):
        if n in have:
            continue
        check_cancel(key)
        ensure_audio()
        check_cancel(key)
        raw = raw_path(d, sid, n)
        if not os.path.exists(raw):
            set_stat(key, stage="video", take=n, takes=want)
            log(f"… {label}: generating video" + (f" (take {n} of {want})" if want > 1 else ""))
            gen_video(prompt, st, raw, key, pname)
        check_cancel(key)
        set_stat(key, stage="assembling", take=n, takes=want)
        assemble(raw, take_path(d, sid, n), None)
        meta_set(d, sid, lambda m, n=n: m["takes"].__setitem__(str(n), {"prompt": prompt, "model": st["video_model"], "created": int(time.time())}))
        if not os.path.exists(fin) or meta_get(d, sid).get("selected") is None:
            select_take(d, sid, n)  # the first finished take is chosen automatically; change it any time
        log(f"✓ {label}: take {n} ready")
    if not os.path.exists(fin):  # e.g. the chosen clip was deleted
        select_take(d, sid, meta_get(d, sid).get("selected") if meta_get(d, sid).get("selected") in take_numbers(d, sid) else take_numbers(d, sid)[0])
    log(f"✓ {label}: done")


def run_scene_job(pname, sid, force):
    run_job((pname, sid), lambda attempt: make_scene(pname, sid, force and attempt == 1), 3)


def stitch(pname):
    p = get_project(pname)
    d = pdir(pname)
    files = [os.path.join(d, f"{s['id']}_final.mp4") for s in p["scenes"]]
    missing = [os.path.basename(f) for f in files if not os.path.exists(f)]
    if missing or not files:
        raise UserError(f"Cannot join yet: scenes not generated ({', '.join(missing) or 'no scenes'})")
    set_stat((pname, STITCH), stage="joining")
    out = os.path.join(os.path.dirname(d), "full.mp4")
    tmp = os.path.join(os.path.dirname(d), "full.tmp.mp4")
    # Join with the concat FILTER: every clip is first converted to the same picture size, frame rate and
    # audio format, so clips made with different settings can never go out of sync.
    n = len(files)
    parts = [f"[{i}:v]scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,"
             f"setsar=1,fps=24,format=yuv420p[v{i}];[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
             for i in range(n)]
    graph = ";".join(parts) + ";" + "".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
    cmd = ["ffmpeg", "-y"]
    for f in files:
        cmd += ["-i", f]
    # The graph is passed inline: -filter_complex_script was removed from newer ffmpeg versions.
    cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", tmp]
    try:
        log(f"… Joining {n} clips into the final video")
        run_ffmpeg(cmd, f"joining {n} clips into the final video")
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    log(f"✓ Final video ready ({duration(out):.0f} seconds)")


def enqueue_stitch(pname):
    pname = safe(pname)
    p = get_project(pname)
    if not p["scenes"]:
        raise UserError("This story has no scenes yet.")
    key = (pname, STITCH)
    with SLOCK:
        if STAT.get(key, {}).get("state") in ACTIVE:
            return {"queued": False, "reason": "active"}
        busy = [s.get("name") or s["id"] for s in p["scenes"] if STAT.get((pname, s["id"]), {}).get("state") in ACTIVE]
        if busy:
            raise Conflict(f"Wait for these scenes to finish first: {', '.join(busy)}.")
        missing = [s.get("name") or s["id"] for s in p["scenes"] if not os.path.exists(os.path.join(cdir(pname), f"{s['id']}_final.mp4"))]
        if missing:
            raise UserError(f"These scenes are not generated yet: {', '.join(missing)}.")
        STAT[key] = {"state": "queued", "stage": "", "error": "", "attempt": 0, "label": "Final video", "t": time.time()}
    JOBS.put((lambda: run_job(key, lambda attempt: stitch(pname), 1), ()))
    return {"queued": True}


# ------------------------------------------------------------------ stories

def split_story(text, n, pname):
    pname = safe(pname)
    if not str(text or "").strip():
        raise UserError("Paste the story text first.")
    if not 1 <= n <= 12:
        raise UserError("Choose between 1 and 12 scenes.")
    if any_active(pname):
        raise Conflict("Scenes are being generated for this story. Cancel them or wait before splitting again.")
    p = get_project(pname)
    chars = jload(CHARS, {})
    st = {**DEFAULT_SETTINGS, **jload(SETS, {})}
    system = ("Split the story into exactly N short video scenes. Reply with ONLY a JSON array, no commentary. Each item: "
              '{"name":"short_slug","characters":[ids from the list, only those visible],'
              '"action":"English description of what happens, the setting and camera, 1-2 sentences, never describe character looks",'
              '"narration":"narration in the same language as the story, 15-25 words, about 10 seconds spoken"}')
    cl = "\n".join(f"- {k}: {v['name']}" for k, v in chars.items())
    d = call("POST", "/v1/chat/completions", {"model": st["chat_model"], "messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": f"N = {n}\nCharacters:\n{cl}\n\nStory:\n{text}"}]}, timeout=180, retries=1)
    try:
        reply = d["choices"][0]["message"]["content"]
        arr = json.loads(re.search(r"\[.*\]", reply, re.S).group(0))
        assert isinstance(arr, list) and arr and all(isinstance(x, dict) for x in arr)
    except Exception:
        raise ApiError("The AI's answer could not be read as a list of scenes. Please try again.")
    # New ids every time, so clips from an earlier split are never mistaken for these scenes.
    p["story"] = text
    p["scenes"] = [{"id": new_id(), "name": str(x.get("name") or f"scene{i+1}"),
                    "characters": [c for c in x.get("characters", []) if c in chars] if isinstance(x.get("characters"), list) else [],
                    "action": str(x.get("action") or ""), "narration": str(x.get("narration") or "")} for i, x in enumerate(arr)]
    return p


def import_project(name, data):
    """Create a story from a JSON file: a list of scenes, or an object with scenes (and optionally characters, style)."""
    if isinstance(data, list):
        data = {"scenes": data}
    if not isinstance(data, dict) or not isinstance(data.get("scenes"), list) or not data["scenes"]:
        raise UserError('This file has no scenes. Use a JSON list of scenes, or an object with a "scenes" list. '
                        'Each scene has "name", "action" and "narration", and optionally "characters".')
    idmap, raw = {}, data.get("characters_to_import") or data.get("characters") or {}
    if isinstance(raw, dict) and raw:
        lib = jload(CHARS, {})
        for k, v in raw.items():
            idmap[str(k)] = cid(k)
            v = {"description": v} if isinstance(v, str) else v
            if isinstance(v, dict):
                lib.setdefault(cid(k), {"name": str(v.get("name") or cid(k).replace("_", " ").title()),
                                        "description": str(v.get("description") or "")})
        jsave(CHARS, lib)
    scenes = []
    for i, x in enumerate(data["scenes"]):
        if not isinstance(x, dict):
            raise UserError(f"Scene {i+1} in the file is not an object.")
        c = x.get("characters")
        scenes.append({"id": new_id(), "name": str(x.get("name") or f"scene{i+1}"),
                       "characters": [idmap.get(str(k), cid(k)) for k in c] if isinstance(c, list) else [],
                       "action": str(x.get("action") or ""), "narration": str(x.get("narration") or ""),
                       "extra": str(x.get("extra") or ""), "negative": str(x.get("negative") or ""),
                       **({"image": str(x["image"])} if x.get("image") else {})})
    base = safe(name or data.get("name") or "imported story")
    final, n = base, 2
    while os.path.exists(ppath(final)):
        final, n = f"{base}-{n}", n + 1
    jsave(ppath(final), {"name": final, "style": str(data.get("style") or DEFAULT_STYLE), "story": str(data.get("story") or ""), "scenes": scenes})
    return final


def export_project(pname):
    p, chars = get_project(pname), jload(CHARS, {})
    used = {c for s in p["scenes"] for c in s.get("characters", [])}
    return {**p, "characters_to_import": {k: chars[k] for k in used if k in chars}}


def state(pname):
    files = sorted(glob.glob(os.path.join(PROJ, "*.json")), key=os.path.getmtime, reverse=True)
    projects = sorted(os.path.splitext(os.path.basename(f))[0] for f in files)
    name = safe(pname) if pname else (os.path.splitext(os.path.basename(files[0]))[0] if files else "story")
    p = jload(ppath(name), None) or new_project(name)
    extra = p.pop("characters_to_import", None)
    if extra:  # drop-in project files can bring their own characters
        lib = jload(CHARS, {})
        for k, v in extra.items():
            lib.setdefault(k, v)
        jsave(CHARS, lib)
        jsave(ppath(name), p)
    return {"characters": jload(CHARS, {}), "settings": {**DEFAULT_SETTINGS, **jload(SETS, {})}, "project": p,
            "projects": projects or [name], "models": MODELS, "has_key": bool(KEY), "has_ffmpeg": HAS_FFMPEG, "build": BUILD}


def media(pname):
    d = cdir(pname)  # read-only: do not create folders just by viewing
    out = {"files": {}, "full": 0, "takes": {}}
    for f in glob.glob(os.path.join(glob.escape(d), "*_final.mp4")):
        out["files"][os.path.basename(f)[:-10]] = int(os.path.getmtime(f))
    for f in glob.glob(os.path.join(glob.escape(d), "*_take*.mp4")):
        m = re.fullmatch(r"(.+)_take(\d+)\.mp4", os.path.basename(f))
        if m:
            out["takes"].setdefault(m.group(1), {"list": []})["list"].append(int(m.group(2)))
    for sid, t in out["takes"].items():
        t["list"].sort()
        t["selected"] = meta_get(d, sid).get("selected")
    full = os.path.join(os.path.dirname(d), "full.mp4")
    out["full"] = int(os.path.getmtime(full)) if os.path.exists(full) else 0
    out["stale"] = bool(out["full"]) and any(t > out["full"] for t in out["files"].values())  # a clip changed after the final video was made
    return out


def jobs_state(pname):
    pname = safe(pname)
    with SLOCK:
        scenes = {sid: {k: v for k, v in st.items() if k != "label"} for (pn, sid), st in STAT.items() if pn == pname and sid != STITCH}
        stitch_st = {k: v for k, v in STAT.get((pname, STITCH), {}).items() if k != "label"}
    with LOCK:
        lines = list(LOG[-60:])
    return {"project": pname, "log": lines, "busy": any_active(), "scenes": scenes, "stitch": stitch_st, "usage": usage_summary(pname), **media(pname)}


# ------------------------------------------------------------------ web server

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, o, code=200):
        b = json.dumps(o, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def fail(self, e):
        code = getattr(e, "code", None) or (502 if isinstance(e, ApiError) else 500)
        if code == 500:
            log("✗ Server error: " + traceback.format_exc()[-600:])
        try:
            self.send_json({"error": why(e)}, code)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                b = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif u.path == "/api/state":
                self.send_json(state(q.get("project")))
            elif u.path == "/api/jobs":
                self.send_json(jobs_state(q.get("project")))
            elif u.path == "/api/takes":  # the prompt and model each take was made with
                get_project(q.get("project"))
                self.send_json(meta_get(cdir(q.get("project")), re.sub(r"[^\w\-]", "", q.get("scene", ""))).get("takes", {}))
            elif u.path == "/api/export":
                p = export_project(q.get("project"))
                b = json.dumps(p, ensure_ascii=False, indent=2).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(p['name'])}.json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif u.path.startswith("/refs/") or u.path.startswith("/files/"):
                parts = unquote(u.path).split("/", 3)
                if len(parts) < 4:
                    return self.send_error(404)
                _, kind, proj, name = parts
                if kind == "refs":
                    path = os.path.join(PROJ, safe(proj), "refs", os.path.basename(name))
                    self.serve_file(path, mimetypes.guess_type(path)[0] or "image/png")
                else:
                    path = os.path.join(PROJ, safe(proj), "full.mp4" if name == "full.mp4" else os.path.join("clips", os.path.basename(name)))
                    self.serve_file(path)
            else:
                self.send_error(404)
        except Exception as e:
            self.fail(e)

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            raise UserError("Bad request length.")
        if n > MAX_BODY:
            raise UserError("That request is too large.")
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise UserError("The request was not valid JSON.")
        if not isinstance(body, dict):
            raise UserError("The request must be a JSON object.")
        return body

    def do_POST(self):
        try:
            body = self.read_body()
            path = urlparse(self.path).path
            if path == "/api/save":
                p = clean_project(body.get("project"))
                jsave(CHARS, clean_characters(body.get("characters")))
                jsave(SETS, clean_settings(body.get("settings")))
                jsave(ppath(p["name"]), p)
                self.send_json({"ok": True})
            elif path == "/api/new":
                p = new_project(body.get("name"))
                if os.path.exists(ppath(p["name"])):
                    raise Conflict(f"A story named '{p['name']}' already exists. Pick it in the list, or choose another name.")
                jsave(ppath(p["name"]), p)
                self.send_json({"name": p["name"]})
            elif path == "/api/import":
                self.send_json({"name": import_project(body.get("name"), body.get("data"))})
            elif path == "/api/split":
                try:
                    count = int(body.get("count"))
                except (TypeError, ValueError):
                    raise UserError("Choose how many scenes to make.")
                p = split_story(body.get("text"), count, body.get("project"))
                jsave(ppath(p["name"]), p)
                self.send_json({"project": p})
            elif path == "/api/generate":
                require_ready()
                pname = safe(body.get("project"))
                p = get_project(pname)
                ids = [str(body["scene"])] if body.get("scene") else [s["id"] for s in p["scenes"]]
                if not ids:
                    raise UserError("This story has no scenes yet.")
                self.send_json(enqueue(pname, ids, bool(body.get("force"))))
            elif path == "/api/preview":
                sc = body.get("scene")
                if not isinstance(sc, dict):
                    raise UserError("Missing scene.")
                self.send_json(preview(sc, clean_characters(body.get("characters") or {}), str((body.get("project") or {}).get("style") or "")))
            elif path == "/api/estimate":
                pname = safe((body.get("project") or {}).get("name") if isinstance(body.get("project"), dict) else body.get("project"))
                p = clean_project(body["project"]) if isinstance(body.get("project"), dict) else get_project(pname)
                st = {**DEFAULT_SETTINGS, **(body["settings"] if isinstance(body.get("settings"), dict) else jload(SETS, {}))}
                ids = [str(body["scene"])] if body.get("scene") else [s["id"] for s in p["scenes"]]
                self.send_json(estimate(pname, p, st, ids, bool(body.get("force"))))
            elif path == "/api/pick":
                try:
                    n = int(body.get("take"))
                except (TypeError, ValueError):
                    raise UserError("Choose a take.")
                pick_take(body.get("project"), str(body.get("scene") or ""), n)
                self.send_json({"ok": True})
            elif path == "/api/cancel":
                self.send_json({"cancelled": cancel(body.get("project"), body.get("scene"))})
            elif path == "/api/enhance":
                require_ready(need_ffmpeg=False)
                self.send_json({"file": enhance(body.get("project"), body.get("image"), body.get("model"), body.get("prompt"))})
            elif path == "/api/stitch":
                require_ready(need_key=False)
                self.send_json(enqueue_stitch(body.get("project")))
            elif path == "/api/models/refresh":
                load_models()
                self.send_json({"ok": not MODELS["error"], "error": MODELS["error"]})
            else:
                self.send_error(404)
        except Exception as e:
            self.fail(e)

    def serve_file(self, path, ctype="video/mp4"):
        if not os.path.isfile(path):
            return self.send_error(404)
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes=") and size:
            try:
                a, b = rng[6:].split(",")[0].split("-", 1)
                if a == "":  # suffix range: the last N bytes
                    start = max(0, size - int(b))
                else:
                    start, end = int(a), min(int(b) if b else size - 1, size - 1)
                if start > end or start >= size:
                    raise ValueError
                code = 206
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    c = f.read(min(65536, left))
                    if not c:
                        break
                    self.wfile.write(c)
                    left -= len(c)
        except (BrokenPipeError, ConnectionResetError):
            pass


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Story Studio</title><style>
:root{--bg:#edf0f4;--panel:#fff;--ink:#18202c;--muted:#5d6878;--line:#d3dae4;--accent:#0e6e63;--warn:#a4262c;--soft:#e4f0ee;--ok:#1b7a3d;--amber:#8a5a00}
@media (prefers-color-scheme:dark){:root{--bg:#141a22;--panel:#1c2430;--ink:#e8edf3;--muted:#9aa6b6;--line:#2d3848;--accent:#4cc2b2;--warn:#ff8a8f;--soft:#1f3a38;--ok:#6fd48f;--amber:#f0c36a}}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 "Avenir Next","Noto Sans Kannada","Kohinoor Kannada","Segoe UI",system-ui,sans-serif}
header{display:flex;gap:10px;align-items:center;padding:12px 20px;background:var(--panel);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5;flex-wrap:wrap}
h1{font-size:18px;margin:0 12px 0 0;letter-spacing:.2px}h2{font-size:15px;margin:0 0 10px}
main{display:grid;grid-template-columns:340px 1fr;gap:18px;padding:18px 20px;align-items:start}
@media(max-width:900px){main{grid-template-columns:1fr}}
section{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
input,textarea,select{width:100%;font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:7px 9px}
textarea{resize:vertical;min-height:70px}label{display:block;color:var(--muted);font-size:13px;margin:8px 0 3px}
button{font:inherit;border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:6px;padding:7px 12px;cursor:pointer}
button.p{background:var(--accent);border-color:var(--accent);color:#fff}button.d{color:var(--warn)}button:disabled{opacity:.5;cursor:not-allowed}
button:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.char{border:1px solid var(--line);border-radius:8px;padding:10px;margin-bottom:10px}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.scene{display:grid;grid-template-columns:1fr 300px;gap:16px;border-top:1px solid var(--line);padding:14px 0}
@media(max-width:1100px){.scene{grid-template-columns:1fr}}
.chips label{display:inline-flex;gap:5px;align-items:center;margin:2px 10px 2px 0;color:var(--ink)}.chips input{width:auto}
video{width:100%;border-radius:8px;background:#000;aspect-ratio:16/9}.ph{aspect-ratio:16/9;border:1px dashed var(--line);border-radius:8px;display:grid;place-items:center;color:var(--muted);font-size:13px}
#log{font:12px/1.5 ui-monospace,Menlo,monospace;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;max-height:180px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
.note{color:var(--muted);font-size:13px}.err{color:var(--warn)}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:13px;border-radius:999px;padding:2px 10px;margin:8px 0 2px;border:1px solid var(--line);background:var(--bg);color:var(--muted);max-width:100%;overflow-wrap:anywhere}
.badge.r{color:var(--accent);border-color:var(--accent)}.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.f{color:var(--warn);border-color:var(--warn);border-radius:8px}.badge.q{color:var(--amber);border-color:var(--amber)}
.spin{width:10px;height:10px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:sp .8s linear infinite;display:inline-block}@keyframes sp{to{transform:rotate(360deg)}}
#toasts{position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:20;max-width:min(420px,90vw)}
.toast{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--accent);border-radius:8px;padding:10px 14px;box-shadow:0 4px 16px rgba(0,0,0,.18);overflow-wrap:anywhere}
.toast.err{border-left-color:var(--warn);color:var(--ink)}.toast.info{border-left-color:var(--amber)}
#banner{background:var(--warn);color:#fff;padding:8px 20px;text-align:center}
.mini{padding:3px 8px;font-size:13px}
.takes{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px}.take{border:1px solid var(--line);border-radius:8px;padding:6px}.take.sel{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.take video{border-radius:6px}label.inl{display:inline-flex;gap:5px;align-items:center;margin:0;color:var(--ink)}label.inl input{width:auto}
.tp{white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.4 ui-monospace,Menlo,monospace;background:var(--bg);border-radius:6px;padding:6px;margin:6px 0 0}
details.pbox{margin-top:10px;border:1px solid var(--line);border-radius:8px;padding:6px 10px}details.pbox summary{cursor:pointer;color:var(--muted)}details.pbox textarea[readonly]{opacity:.85;min-height:90px}
.warn{color:var(--amber)}
</style></head><body><div id="banner" hidden>Lost contact with the studio server. Trying again… (is it still running in your terminal?)</div>
<header><h1>Story Studio</h1><div id="top" class="row" style="flex:1"></div></header>
<main><div id="left"></div><div id="right"></div></main><div id="toasts" aria-live="polite"></div>
<script>
const $=s=>document.querySelector(s),e=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fresh=()=>({files:{},full:0,scenes:{},stitch:{},log:[],takes:{},usage:null});
let S,M=fresh(),busy=false,lastAct=0,dirty=false,offline=0,inflight=false,again=false,pt,estT,pvT,lastSig='';
const openP=new Set(),enc=encodeURIComponent;
const beautifying=new Set();
async function api(p,b){let r;try{r=await fetch(p,b?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}:{})}catch(x){throw new Error('Cannot reach the studio server. Is it still running?')}
let j={};try{j=await r.json()}catch(x){}
if(!r.ok||j.error){const er=new Error(j.error||('Request failed ('+r.status+')'));er.status=r.status;throw er}return j}
function toast(m,k){const t=document.createElement('div');t.className='toast '+(k||'');t.textContent=m;$('#toasts').appendChild(t);setTimeout(()=>t.remove(),k=='err'?10000:5000)}
async function act(fn){try{await fn()}catch(x){toast(x.message,x.status==409?'info':'err')}}
async function load(n){S=await api('/api/state'+(n?'?project='+encodeURIComponent(n):''));M=fresh();dirty=false;draw();poll()}
async function save(){await api('/api/save',{characters:S.characters,settings:S.settings,project:S.project});dirty=false;mark()}
async function doSave(){await save();toast('Saved','ok')}
function mark(){const d=$('#dirty');if(d)d.textContent=dirty?'Unsaved changes':''}
document.addEventListener('input',()=>{dirty=true;mark();refreshOpenPrompts()});
window.addEventListener('beforeunload',ev=>{if(dirty){ev.preventDefault();ev.returnValue=''}});
function opts(list,cur){const l=list.includes(cur)||!cur?list:[cur,...list];return l.map(m=>`<option ${m==cur?'selected':''}>${e(m)}</option>`).join('')}
async function switchProject(v){try{await save()}catch(x){draw();throw x}await load(v)}
function draw(){const P=S.project,c=S.characters,s=S.settings;
$('#top').innerHTML=`<select style="width:200px" aria-label="Story" onchange="act(()=>switchProject(this.value))">${opts(S.projects,P.name)}</select>
<button onclick="act(newStory)">New story</button>
<button onclick="$('#imp').click()" title="Create a story from a JSON file of scenes and prompts">Import…</button><input id="imp" type="file" accept=".json,application/json" hidden onchange="act(()=>importFile(this))">
<button onclick="act(exportStory)" title="Download this story as a JSON file">Export</button>
<span id="sum" class="note" style="flex:1"></span><span id="dirty" class="note"></span>
<button onclick="act(doSave)">Save</button>
<button class="d" id="bCancel" hidden onclick="act(cancelAll)">Cancel all</button>
<button class="p" id="bGen" onclick="act(()=>gen(null,false))">Generate all scenes</button>
<button class="p" id="bStitch" onclick="act(stitch)">Make final video</button>`;
$('#left').innerHTML=`<section><h2>Characters</h2>${Object.entries(c).map(([k,v])=>`<div class="char"><div class="row"><input value="${e(v.name)}" aria-label="Character name" oninput="S.characters['${k}'].name=this.value" style="flex:1"><button class="d" onclick="delChar('${k}')">Remove</button></div>
<label>Look (same words go into every scene)</label><textarea oninput="S.characters['${k}'].description=this.value">${e(v.description)}</textarea></div>`).join('')||'<p class="note">No characters yet. Add one to keep a face and outfit consistent.</p>'}
<button onclick="addChar()">Add character</button></section>
<section><h2>Models and voice</h2>${S.models.error?`<p class="err note">${e(S.models.error)}</p>`:''}${S.has_key?'':'<p class="err note">RAPIDROUTER_API_KEY is not set. Export it and restart the studio.</p>'}${S.has_ffmpeg?'':'<p class="err note">ffmpeg is not installed, so clips cannot be assembled.</p>'}
<label>Video model</label><select onchange="S.settings.video_model=this.value">${opts(S.models.video,s.video_model)}</select>
<label>Extra video fields (JSON)</label><input value="${e(s.video_extra)}" oninput="S.settings.video_extra=this.value">
<label>Narration model</label><select onchange="S.settings.tts_model=this.value">${opts(S.models.tts,s.tts_model)}</select>
<div class="row"><div style="flex:1"><label>Voice</label><input value="${e(s.voice)}" oninput="S.settings.voice=this.value"></div><div style="flex:1"><label>Language</label><input value="${e(s.language)}" oninput="S.settings.language=this.value"></div></div>
<label>Model that splits stories</label><input value="${e(s.chat_model)}" oninput="S.settings.chat_model=this.value">
<label>Image model (beautifies photos)</label><input value="${e(s.image_model)}" oninput="S.settings.image_model=this.value">
<label>Beautify instructions</label><textarea style="min-height:110px" oninput="S.settings.enhance_prompt=this.value">${e(s.enhance_prompt)}</textarea>
<label>Cost rates (for estimates)</label><div class="row"><div style="flex:1"><label>Per video</label><input type="number" min="0" step="any" value="${e(s.cost_video)}" oninput="S.settings.cost_video=this.value"></div><div style="flex:1"><label>Per narration</label><input type="number" min="0" step="any" value="${e(s.cost_tts)}" oninput="S.settings.cost_tts=this.value"></div><div style="flex:1"><label>Unit</label><input value="${e(s.cost_unit)}" oninput="S.settings.cost_unit=this.value"></div></div>
<p class="note">The model list does not include prices, so enter your own rates to see cost estimates.</p>
<div style="margin-top:10px"><button onclick="act(reloadModels)">Reload model lists</button></div></section>`;
$('#right').innerHTML=`<section><h2>Cost and time</h2><div id="est" class="note">Working it out…</div><div id="spent" class="note" style="margin-top:4px"></div></section>
<section><h2>Story</h2><label>Visual style (added to every prompt)</label><input value="${e(P.style)}" oninput="S.project.style=this.value">
<label>Full story text</label><textarea style="min-height:130px" oninput="S.project.story=this.value">${e(P.story)}</textarea>
<div class="row" style="margin-top:10px"><label style="margin:0" for="cnt">Scenes</label><input id="cnt" type="number" min="1" max="12" value="${P.scenes.length||4}" style="width:70px">
<button class="p" id="splitb" onclick="act(split)">Split story into scenes</button><span class="note">Replaces the scenes below.</span></div>
<div class="row" style="margin-top:8px"><label style="margin:0" for="tkall">Takes per scene</label><input id="tkall" type="number" min="1" max="4" value="${(P.scenes[0]&&P.scenes[0].takes)||1}" style="width:70px" onchange="setAllTakes(this.value)"><span class="note">Make 2 to 4 versions of every video scene, then pick the best.</span></div></section>
<section><h2>Scenes</h2>${P.scenes.map((x,i)=>sceneHtml(x,i)).join('')||'<p class="note">Split your story above, import a file, or add a scene.</p>'}
<button onclick="addScene()">Add scene</button></section>
<section><h2>Final video</h2><div id="stb"></div><div id="full"></div></section>
<section><h2>Progress</h2><div id="log"></div><p class="note" style="margin-bottom:0">Build ${e(S.build.commit)} · ffmpeg ${e(S.build.ffmpeg)} · full details are written to ${e(S.build.logfile)}</p></section>`;[...openP].forEach(id=>{if(!P.scenes.some(x=>x.id==id))openP.delete(id)});media();paint();mark();openP.forEach(refreshPrompt);refreshEstimate()}
function sceneHtml(x,i){const c=S.characters,n=S.project.scenes.length;return `<div class="scene"><div><div class="row"><input value="${e(x.name)}" aria-label="Scene name" oninput="S.project.scenes[${i}].name=this.value" style="flex:1">
<span id="a-${x.id}" class="row"></span>
<button class="mini" title="Move up" ${i?'':'disabled'} onclick="moveScene(${i},-1)">▲</button><button class="mini" title="Move down" ${i<n-1?'':'disabled'} onclick="moveScene(${i},1)">▼</button><button class="mini" title="Duplicate this scene" onclick="dupScene(${i})">Copy</button></div>
<div id="b-${x.id}"></div>
<div class="chips">${Object.entries(c).map(([k,v])=>`<label><input type="checkbox" ${x.characters.includes(k)?'checked':''} onchange="tog(${i},'${k}',this.checked)">${e(v.name)}</label>`).join('')}</div>
<label>What happens (English, for the video model)</label><textarea oninput="S.project.scenes[${i}].action=this.value">${e(x.action)}</textarea>
<label>Narration</label><textarea lang="kn" oninput="S.project.scenes[${i}].narration=this.value">${e(x.narration)}</textarea>
<div class="row" style="margin-top:8px"><label style="margin:0" for="tk-${x.id}">Takes</label><select id="tk-${x.id}" style="width:auto" ${x.image?'disabled title="A photo scene makes one version"':''} onchange="S.project.scenes[${i}].takes=+this.value">${[1,2,3,4].map(n=>`<option ${(x.takes||1)==n?'selected':''}>${n}</option>`).join('')}</select><span class="note">versions to compare, then pick the best</span></div>
<details class="pbox" ${openP.has(x.id)?'open':''} ontoggle="promptToggle('${x.id}',this)"><summary>Prompt preview and options</summary>
<label>Extra details (added after the action)</label><input value="${e(x.extra||'')}" oninput="S.project.scenes[${i}].extra=this.value">
<label>Things to avoid</label><input value="${e(x.negative||'')}" placeholder="e.g. blurry faces, extra fingers, text" oninput="S.project.scenes[${i}].negative=this.value">
<label>Exact prompt sent to the video model</label><textarea id="pv-${x.id}" readonly></textarea><div id="pc-${x.id}" class="note"></div>
<label class="inl" style="margin-top:8px"><input type="checkbox" ${x.prompt_override?'checked':''} onchange="act(()=>customPrompt(${i},this.checked))">Write the whole prompt myself</label>
${x.prompt_override?`<textarea style="min-height:120px;margin-top:6px" aria-label="Custom prompt" oninput="S.project.scenes[${i}].prompt_override=this.value">${e(x.prompt_override)}</textarea>`:''}</details>
<label>Photo file (optional, replaces the AI video; put it in the story's refs folder)</label><input value="${e(x.image||'')}" oninput="S.project.scenes[${i}].image=this.value">
${x.image?`<div class="row" style="margin-top:8px"><button onclick="act(()=>beautify(${i}))">Beautify photo with AI</button><span class="note">Makes a sharper, more beautiful version and switches this scene to it.</span></div>
<img alt="Scene photo" style="max-width:280px;border-radius:8px;margin-top:8px" src="/refs/${encodeURIComponent(S.project.name)}/${encodeURIComponent(x.image)}">`:''}</div><div id="m-${x.id}"></div></div>`}
const LBL={video:'Generating video',narration:'Generating narration',assembling:'Assembling clip',starting:'Starting',retrying:'Waiting to retry',cancelling:'Cancelling',joining:'Joining clips'};
function badge(st,done){
if(st.state=='queued')return '<span class="badge q">Waiting in queue</span>';
if(st.state=='running')return `<span class="badge r"><i class="spin"></i>${e(LBL[st.stage]||'Working')}${st.takes>1&&st.take?` (take ${st.take} of ${st.takes})`:''}${st.attempt>1?` (attempt ${st.attempt} of 3)`:''}</span>`;
if(st.state=='failed')return `<span class="badge f">Failed: ${e(st.error)}</span>`;
if(st.state=='cancelled')return '<span class="badge">Cancelled</span>';
return done?'<span class="badge ok">✓ Ready</span>':''}
const isAct=st=>st&&(st.state=='queued'||st.state=='running');
function paint(){if(!S||!$('#sum'))return;let ready=0,run=0,que=0,fail=0;const sc=M.scenes||{},n=S.project.scenes.length;
S.project.scenes.forEach((x,i)=>{const st=sc[x.id]||{},done=!!M.files[x.id],cmp=done&&(x.image||Math.max(((M.takes||{})[x.id]||{list:[]}).list.length,1)>=(x.takes||1)),a=$('#a-'+x.id),b=$('#b-'+x.id);
if(done)ready++;if(st.state=='running')run++;if(st.state=='queued')que++;if(st.state=='failed')fail++;if(!a)return;
const sig=JSON.stringify([st.state,st.stage,st.error,st.attempt,st.take,done,cmp,i]);if(a.dataset.sig===sig)return;a.dataset.sig=sig;
const active=isAct(st);
a.innerHTML=active?`<button class="d" onclick="act(()=>cancel('${x.id}'))">${st.stage=='cancelling'?'Cancelling…':'Cancel'}</button>`
:`<button ${cmp?'disabled title="Already generated. Use Redo to regenerate, or raise Takes to make more versions."':''} onclick="act(()=>gen('${x.id}',false))">${st.state=='failed'?'Retry':'Generate'}</button><button onclick="act(()=>gen('${x.id}',true))">Redo</button><button class="d" onclick="delScene(${i})">Remove</button>`;
if(active&&st.stage=='cancelling')a.firstChild.disabled=true;
b.innerHTML=badge(st,done)});
const stI=M.stitch||{},stAct=isAct(stI),any=Object.values(sc).some(isAct);
$('#sum').textContent=`${ready} of ${n} scenes ready`+(run?` · ${run} generating`:'')+(que?` · ${que} waiting`:'')+(fail?` · ${fail} failed`:'')+(stAct?' · joining final video…':'');
$('#bCancel').hidden=!any;const bs=$('#bStitch');bs.disabled=stAct;bs.textContent=stAct?'Making final video…':'Make final video';
const sp=$('#splitb');if(sp)sp.disabled=any||sp.dataset.working=='1';
const sb=$('#stb');if(sb)sb.innerHTML=stI.state=='failed'||stAct?badge(stI,false):''}
function media(){if(!S)return;const n=S.project.name;S.project.scenes.forEach(x=>{const el=$('#m-'+x.id);if(!el)return;const t=M.files[x.id],tk=(M.takes||{})[x.id]||{list:[],selected:null};
const k=JSON.stringify([t||0,tk.list,tk.selected]);if(el.dataset.t===k)return;el.dataset.t=k;
let h=t?`<video controls preload="metadata" src="/files/${enc(n)}/${x.id}_final.mp4?t=${t}"></video>`:'<div class="ph">Not generated yet</div>';
if(tk.list.length>1)h+=`<div class="takes">${tk.list.map(q=>`<div class="take ${tk.selected==q?'sel':''}"><video controls preload="metadata" src="/files/${enc(n)}/${x.id}_take${q}.mp4?t=${t}"></video><div class="row"><label class="inl"><input type="radio" name="pk-${x.id}" ${tk.selected==q?'checked':''} onchange="act(()=>pick('${x.id}',${q}))">Take ${q}</label><button class="mini" onclick="act(()=>showTakePrompt('${x.id}',${q}))">Prompt</button></div><pre class="tp" id="tp-${x.id}-${q}" hidden></pre></div>`).join('')}</div><p class="note">Choose the take that goes into the final video.</p>`;
el.innerHTML=h});
const f=$('#full'),fk=M.full+'|'+(M.stale?1:0);if(f&&f.dataset.t!=fk){f.dataset.t=fk;f.innerHTML=M.full?`${M.stale?'<p class="warn">Some clips changed after this video was made. Select Make final video to update it.</p>':''}<video controls preload="metadata" src="/files/${enc(n)}/full.mp4?t=${M.full}"></video><p><a href="/files/${enc(n)}/full.mp4" download="${e(n)}.mp4">Download final video</a></p>`:'<p class="note">Generate every scene, then choose Make final video.</p>'}}
async function poll(){if(!S)return;if(inflight){again=true;return}inflight=true;let delay;
try{const j=await api('/api/jobs?project='+encodeURIComponent(S.project.name));
if(j.project===S.project.name){M=j;busy=j.busy;const l=$('#log');if(l){l.textContent=j.log.join('\n');l.scrollTop=1e6}media();paint();spent();const sg=JSON.stringify([j.files,j.takes,Object.values(j.scenes).map(v=>v.state)]);if(sg!==lastSig){lastSig=sg;refreshEstimate()}}
offline=0;$('#banner').hidden=true;delay=busy||Date.now()-lastAct<15000?1500:5000}
catch(x){offline++;$('#banner').hidden=offline<2;delay=Math.min(2000*offline,15000)}
finally{inflight=false}
if(again){again=false;delay=0}clearTimeout(pt);pt=setTimeout(poll,delay)}
async function beautify(i){const x=S.project.scenes[i],img=x.image;if(beautifying.has(img)){toast('This photo is already being beautified.','info');return}
beautifying.add(img);try{await save();toast('Beautifying photo… this can take a minute.','info');
const r=await api('/api/enhance',{project:S.project.name,image:x.image,model:S.settings.image_model,prompt:S.settings.enhance_prompt});
x.image=r.file;await save();draw();toast('Photo beautified','ok')}finally{beautifying.delete(img)}}
async function gen(id,force){if(force){const r=await api('/api/estimate',{project:S.project,settings:S.settings,scene:id,force:true});if(!confirm('Redo discards this clip and all its takes, then generates again.\n\n'+estText(r)+'\n\nContinue?'))return}
await save();const r=await api('/api/generate',{project:S.project.name,scene:id,force});lastAct=Date.now();
r.queued.forEach(q=>M.scenes[q]={state:'queued'});
const cnt=w=>r.skipped.filter(s=>s.reason==w).length,p=[];
if(r.queued.length)p.push(`${r.queued.length} scene${r.queued.length>1?'s':''} queued`);
if(cnt('active'))p.push(`${cnt('active')} already in progress`);
if(cnt('done'))p.push(`${cnt('done')} already generated (use Redo to regenerate)`);
if(cnt('missing'))p.push('scene not found, try Save and reload');
toast(p.join(' · ')||'Nothing to do',r.queued.length?'ok':'info');paint();poll()}
const plural=(n,w)=>n+' '+w+(n==1?'':'s');
function fmtTime(s){if(s<45)return 'under a minute';const m=Math.round(s/60);if(m<60)return m+' min';return Math.floor(m/60)+' h'+(m%60?' '+(m%60)+' min':'')}
function estText(r){if(!r.scenes)return 'Nothing to generate right now.';const p=[plural(r.scenes,'scene'),plural(r.videos,'video')+(r.narrations?' + '+plural(r.narrations,'narration'):'')];
p.push(r.credits===null?'set your rates under Models and voice to see the cost':`about ${r.credits} ${r.unit}`);
p.push('about '+fmtTime(r.seconds)+(r.measured?` (from your last ${plural(r.measured,'clip')})`:' (a rough guess until you have made a clip)'));return p.join(' · ')}
function refreshEstimate(){clearTimeout(estT);estT=setTimeout(async()=>{if(!S)return;const el=$('#est');try{const r=await api('/api/estimate',{project:S.project,settings:S.settings});const t='Generate all: '+estText(r);if(el)el.textContent=t;const b=$('#bGen');if(b)b.title=t}catch(x){if(el)el.textContent='Estimate unavailable: '+x.message}},500)}
function spent(){const u=M.usage,el=$('#spent');if(!el||!u)return;el.textContent=(u.videos||u.narrations)?`Spent so far on this story: ${plural(u.videos,'video')} and ${plural(u.narrations,'narration')}`+(u.credits===null?'':` · about ${u.credits} ${u.unit}`)+' (includes Redo and retries)':'Nothing generated yet. Usage is counted from the first generation made with this version.'}
async function promptToggle(id,d){if(d.open){openP.add(id);refreshPrompt(id)}else openP.delete(id)}
async function refreshPrompt(id){const x=S.project.scenes.find(s=>s.id==id),el=$('#pv-'+id);if(!x||!el)return;
try{const r=await api('/api/preview',{project:{style:S.project.style},scene:x,characters:S.characters});el.value=r.prompt;const c=$('#pc-'+id);if(c)c.textContent=r.note||''}catch(err){el.value='(could not build the preview: '+err.message+')'}}
function refreshOpenPrompts(){clearTimeout(pvT);pvT=setTimeout(()=>{openP.forEach(refreshPrompt);refreshEstimate()},500)}
async function customPrompt(i,on){const x=S.project.scenes[i];
if(on){x.prompt_override='';const r=await api('/api/preview',{project:{style:S.project.style},scene:x,characters:S.characters});x.prompt_override=r.prompt||' '}else x.prompt_override='';dirty=true;draw()}
function setAllTakes(v){v=Math.max(1,Math.min(4,parseInt(v)||1));S.project.scenes.forEach(x=>x.takes=v);dirty=true;draw()}
async function pick(id,n){try{await api('/api/pick',{project:S.project.name,scene:id,take:n})}catch(x){$('#m-'+id).dataset.t='';media();throw x}
toast(`Take ${n} chosen`+(M.full?'. Make the final video again to use it.':''),'ok');lastAct=Date.now();poll()}
async function showTakePrompt(id,n){const el=$('#tp-'+id+'-'+n);if(!el.hidden){el.hidden=true;return}
const r=await api('/api/takes?project='+enc(S.project.name)+'&scene='+enc(id)),m=r[String(n)]||{};
el.textContent=(m.prompt||'(the prompt was not recorded)')+(m.model?'\n\nModel: '+m.model:'');el.hidden=false}
async function cancel(id){await api('/api/cancel',{project:S.project.name,scene:id});lastAct=Date.now();poll()}
async function cancelAll(){if(!confirm('Cancel everything that is waiting or running for this story?'))return;await api('/api/cancel',{project:S.project.name});lastAct=Date.now();poll()}
async function stitch(){await save();const r=await api('/api/stitch',{project:S.project.name});lastAct=Date.now();
if(r.queued){M.stitch={state:'queued'};paint();toast('Joining clips into the final video…','ok')}else toast('The final video is already being made.','info');poll()}
async function split(){if(!S.project.story.trim())throw new Error('Paste the story text first.');
if(S.project.scenes.length&&!confirm(`This replaces the ${S.project.scenes.length} scene(s) below. Continue?`))return;
const b=$('#splitb');b.dataset.working='1';b.disabled=true;b.textContent='Splitting…';
try{await save();const r=await api('/api/split',{project:S.project.name,text:S.project.story,count:$('#cnt').value});S.project=r.project;M=fresh();draw()}
finally{b.dataset.working='0';b.disabled=false;b.textContent='Split story into scenes';paint()}}
async function reloadModels(){await save();const r=await api('/api/models/refresh',{});await load(S.project.name);toast(r.ok?'Model lists reloaded':r.error,r.ok?'ok':'err')}
async function importFile(inp){const f=inp.files[0];inp.value='';if(!f)return;let data;
try{data=JSON.parse(await f.text())}catch(x){throw new Error('That file is not valid JSON: '+x.message)}
await save();const r=await api('/api/import',{name:f.name.replace(/\.json$/i,''),data});await load(r.name);toast('Imported as "'+r.name+'"','ok')}
async function exportStory(){await save();location.href='/api/export?project='+encodeURIComponent(S.project.name)}
function addChar(){const k=(prompt('Short id, e.g. old_man')||'').trim().replace(/\W+/g,'_').toLowerCase();if(!k)return;if(S.characters[k]){toast('That id already exists.','info');return}S.characters[k]={name:k.replace(/_/g,' '),description:''};dirty=true;draw()}
function delChar(k){if(confirm('Remove this character from the library?')){delete S.characters[k];S.project.scenes.forEach(s=>s.characters=s.characters.filter(c=>c!=k));dirty=true;draw()}}
function tog(i,k,on){const a=S.project.scenes[i].characters;S.project.scenes[i].characters=on?[...new Set([...a,k])]:a.filter(c=>c!=k)}
function addScene(){const n=S.project.scenes.length+1;S.project.scenes.push({id:'s'+Date.now().toString(36),name:'scene'+n,characters:[],action:'',narration:''});dirty=true;draw()}
function dupScene(i){const x=S.project.scenes[i];S.project.scenes.splice(i+1,0,{...JSON.parse(JSON.stringify(x)),id:'s'+Date.now().toString(36),name:x.name+' copy'});dirty=true;draw()}
function moveScene(i,d){const a=S.project.scenes,j=i+d;if(j<0||j>=a.length)return;[a[i],a[j]]=[a[j],a[i]];dirty=true;draw()}
function delScene(i){const x=S.project.scenes[i];if(isAct((M.scenes||{})[x.id])){toast('This scene is being generated. Cancel it first.','info');return}
if(M.files[x.id]&&!confirm('Remove this scene? Its generated clip stays on disk but is no longer part of the story.'))return;S.project.scenes.splice(i,1);dirty=true;draw()}
async function newStory(){const n=prompt('Name of the new story');if(!n)return;await save();const r=await api('/api/new',{name:n});await load(r.name)}
act(()=>load());
</script></body></html>"""


BUILD = build_info()


def main():
    seed()
    for k, v in BUILD.items():
        dlog(f"BUILD {k}: {v}")
    print(f"Build {BUILD['commit']} | {BUILD['file']} (modified {BUILD['modified']})\nffmpeg: {BUILD['ffmpeg']}\nLog file: {LOGFILE}")
    if BUILD["uses_filter_complex_script"]:
        print("WARNING: this file still uses -filter_complex_script, which newer ffmpeg rejects. Run: git pull")
    if not KEY:
        print("Warning: RAPIDROUTER_API_KEY is not set. You can browse the studio, but nothing can be generated.")
    if not HAS_FFMPEG:
        print("Warning: ffmpeg/ffprobe not found on PATH. Install ffmpeg to assemble clips.")
    threading.Thread(target=load_models, daemon=True).start()
    for _ in range(WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    try:
        srv = ThreadingHTTPServer((HOST, PORT), H)
    except OSError as e:
        sys.exit(f"Cannot start on {HOST}:{PORT} ({e}). Another copy may already be running. "
                 "Close it, or choose another port with STUDIO_PORT=8766.")
    url = f"http://{HOST}:{PORT}"
    print(f"Story Studio running at {url}  (Ctrl+C to stop)")
    if not os.environ.get("STUDIO_NO_BROWSER"):
        threading.Timer(1, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping. Any video already sent to the service is remembered, so Generate resumes it next time.")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
