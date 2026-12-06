#!/usr/bin/env python3
"""
Story Studio: define characters, split a story into scenes, generate clips with Rapid Router,
add Kannada (or any language) narration, and stitch one final video.

  export RAPIDROUTER_API_KEY=sk-rr-...
  pip install requests        (ffmpeg + ffprobe must be installed)
  python3 story_studio.py     -> opens http://127.0.0.1:8765

Data lives in ~/StoryStudio (characters, settings, one JSON file + folder per story).
"""
import base64, glob, json, os, queue, re, subprocess, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote
import requests

BASE = "https://rapidrouter.ai/api"
KEY = os.environ.get("RAPIDROUTER_API_KEY", "")
ROOT = os.path.expanduser("~/StoryStudio")
PROJ = os.path.join(ROOT, "projects")
CHARS, SETS = os.path.join(ROOT, "characters.json"), os.path.join(ROOT, "settings.json")
os.makedirs(PROJ, exist_ok=True)
DEFAULT_SETTINGS = {"video_model": "fastvideo/fastwan-qad-fp8-1.3b", "video_extra": "{}",
                    "tts_model": "sarvam/bulbul-v3", "voice": "ritu", "language": "kn-IN",
                    "chat_model": "google/gemini-flash-latest",
                    "image_model": "black-forest-labs/flux.1-kontext-dev",
                    "enhance_prompt": ("Turn this into a beautiful, sharp, high-resolution cinematic devotional photograph of the same "
                                       "sacred stone idol and shrine. Keep the idol, its shape and face, the ornate arch, the garlands and the lamp "
                                       "exactly the same. Improve it with soft warm golden light, rich natural colors, fine detail, a clean "
                                       "uncluttered background and gentle depth of field. Remove stray people and clutter. No text.")}
DEFAULT_STYLE = "Cinematic, warm golden light, traditional Indian devotional painting style, rich colors, smooth slow camera movement"
LOG, LOCK, JOBS = [], threading.Lock(), queue.Queue()
MODELS = {"video": [], "tts": [], "error": ""}


def jload(p, d):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return d


def jsave(p, o):
    json.dump(o, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


def log(m):
    m = str(m)
    if len(m) > 500:
        m = m[:500] + f"… [{len(m)} characters, shortened]"
    with LOCK:
        LOG.append(m)
        del LOG[:-300]
    print(m, flush=True)


def call(method, path, body=None, timeout=120):
    r = requests.request(method, BASE + path, timeout=timeout, json=body,
                         headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    try:
        j = r.json()
    except Exception:
        r.raise_for_status()
        raise
    if r.status_code >= 400 or j.get("ok") is False:
        raise RuntimeError(f"{r.status_code}: {j.get('error', j)}")
    return j.get("data", j)


def safe(name):
    return re.sub(r"[^\w\- ]", "", name or "").strip() or "story"


def pdir(name):
    d = os.path.join(PROJ, safe(name), "clips")
    os.makedirs(d, exist_ok=True)
    return d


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


def load_models():
    try:
        d = call("GET", "/v1/media/models", timeout=30)["data"]
        MODELS["video"] = sorted(m["id"] for m in d if m["kind"] == "video")
        MODELS["tts"] = sorted(m["id"] for m in d if m["kind"] == "tts")
        MODELS["error"] = ""
    except Exception as e:
        MODELS["error"] = f"Could not load model lists: {e}"


def prompt_for(scene, chars, style):
    who = " ".join(chars[c]["description"].rstrip(".") + "." for c in scene["characters"] if c in chars)
    return (f"{style}. {who} {scene['action']} The characters look exactly the same as described. "
            "No text, no subtitles, no watermark.")


def save_video(video, path):
    """The gateway may return a web link, a provider object, or the video itself as a data: URL."""
    if isinstance(video, dict):
        video = video.get("url") or video.get("video_url") or video.get("uri") or ""
    if not isinstance(video, str) or not video:
        raise RuntimeError("The model finished but returned no video data.")
    if video.startswith("data:"):
        open(path, "wb").write(base64.b64decode(video.split(",", 1)[1]))
        return
    with requests.get(video, stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for c in r.iter_content(1 << 20):
                f.write(c)


def gen_video(prompt, st, path):
    job = path + ".job"  # remembers a paid job so an interrupted run never pays twice
    vid, video, b64 = None, None, None
    if os.path.exists(job):
        vid = open(job).read().strip()
        try:
            s = call("POST", "/v1/videos/generations/status", {"id": vid}, timeout=60)
            if s["status"] == "done":
                video, b64 = s.get("video"), s.get("video_b64")
            elif s["status"] != "processing":
                vid = None
        except Exception:
            vid = None
    if not vid:
        extra = json.loads(st.get("video_extra") or "{}")
        d = call("POST", "/v1/videos/generations", {"model": st["video_model"], "prompt": prompt, **extra})
        vid = d["id"]
        open(job, "w").write(vid)
        if d.get("status") == "done":
            video = d.get("video")
    while not (video or b64):
        time.sleep(5)
        s = call("POST", "/v1/videos/generations/status", {"id": vid}, timeout=60)
        if s["status"] in ("failed", "expired"):
            os.remove(job)
            raise RuntimeError(f"video job {s['status']}: {str(s)[:200]}")
        if s["status"] == "done":
            video, b64 = s.get("video"), s.get("video_b64")
    if b64:
        open(path, "wb").write(base64.b64decode(b64))
    else:
        save_video(video, path)
    os.remove(job)


def duration(p):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                          "-of", "default=nw=1:nk=1", p]).decode().strip())


def merge(video, audio, out):
    loop = duration(video) < duration(audio)  # loop short clips; otherwise pad audio with silence
    subprocess.run(["ffmpeg", "-y", *(["-stream_loop", "-1"] if loop else []), "-i", video, "-i", audio,
                    "-map", "0:v:0", "-map", "1:a:0", *([] if loop else ["-af", "apad"]), "-shortest",
                    "-vf", "scale=1280:720:force_original_aspect_ratio=decrease:flags=lanczos,"
                           "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1",
                    "-r", "24", "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "2", out],
                   check=True, capture_output=True)


def enhance(pname, name, model, prompt):
    """Send a reference photo to an image-edit model and save the result next to it in refs/."""
    import mimetypes
    refs = os.path.join(PROJ, safe(pname), "refs")
    src = os.path.join(refs, os.path.basename(name))
    if not os.path.isfile(src):
        raise RuntimeError(f"Photo not found: {src}")
    mime = mimetypes.guess_type(src)[0] or "image/png"
    url = f"data:{mime};base64," + base64.b64encode(open(src, "rb").read()).decode()
    d = call("POST", "/v1/images/edits", {"model": model, "prompt": prompt, "image": url}, timeout=300)
    item = d["data"][0]
    stem = re.sub(r"_ai\d+$", "", os.path.splitext(os.path.basename(name))[0])
    n = 1
    while os.path.exists(os.path.join(refs, f"{stem}_ai{n}.png")):
        n += 1
    out = f"{stem}_ai{n}.png"
    if item.get("b64_json"):
        open(os.path.join(refs, out), "wb").write(base64.b64decode(item["b64_json"]))
    else:
        r = requests.get(item["url"], timeout=120)
        r.raise_for_status()
        open(os.path.join(refs, out), "wb").write(r.content)
    return out


def kenburns(img, audio, out):
    """Slow zoom over a still photo (blurred fill behind it) for the length of the narration."""
    fc = ("[0:v]split=2[a][b];[a]scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,gblur=sigma=30[bg];"
          "[b]scale=-2:640:flags=lanczos[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,"
          "zoompan=z='min(zoom+0.0008,1.18)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1280x720:fps=24,format=yuv420p[v]")
    subprocess.run(["ffmpeg", "-y", "-loop", "1", "-framerate", "24", "-i", img, "-i", audio, "-filter_complex", fc,
                    "-map", "[v]", "-map", "1:a:0", "-t", f"{duration(audio) + 0.6:.2f}",
                    "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-ar", "44100", "-ac", "2", out], check=True, capture_output=True)


def make_scene(pname, sid, force):
    st, chars, p = jload(SETS, DEFAULT_SETTINGS), jload(CHARS, {}), jload(os.path.join(PROJ, safe(pname) + ".json"), None)
    sc = next(s for s in p["scenes"] if s["id"] == sid)
    d = pdir(pname)
    raw, aud, fin = (os.path.join(d, f"{sid}{x}") for x in (".mp4", ".audio", "_final.mp4"))
    if force:
        for f in (raw, aud, fin, raw + ".job"):
            if os.path.exists(f):
                os.remove(f)
    if os.path.exists(fin):
        return log(f"• {sc['name']}: already done (use Redo to regenerate)")
    img = sc.get("image")
    if img and not os.path.isabs(img):
        img = os.path.join(os.path.dirname(d), "refs", img)
    if img and not os.path.exists(img):
        raise RuntimeError(f"{sc['name']}: photo not found at {img}")
    if not img and not os.path.exists(raw):
        log(f"… {sc['name']}: generating video")
        gen_video(prompt_for(sc, chars, p["style"]), st, raw)
    if not os.path.exists(aud):
        log(f"… {sc['name']}: generating narration")
        body = {"model": st["tts_model"], "input": sc["narration"], "language": st["language"]}
        if st.get("voice"):
            body["voice"] = st["voice"]
        open(aud, "wb").write(base64.b64decode(call("POST", "/v1/audio/speech", body)["audio"]))
    kenburns(img, aud, fin) if img else merge(raw, aud, fin)
    log(f"✓ {sc['name']}: done")


def stitch(pname):
    p = jload(os.path.join(PROJ, safe(pname) + ".json"), None)
    d = pdir(pname)
    files = [os.path.join(d, f"{s['id']}_final.mp4") for s in p["scenes"]]
    missing = [os.path.basename(f) for f in files if not os.path.exists(f)]
    if missing:
        return log(f"✗ Cannot stitch: scenes not generated yet ({', '.join(missing)})")
    out = os.path.join(os.path.dirname(d), "full.mp4")
    # Join with the concat FILTER: every clip is first converted to the same picture size, frame rate and
    # audio format, so clips made with different settings can never go out of sync.
    n = len(files)
    parts = [f"[{i}:v]scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,"
             f"setsar=1,fps=24,format=yuv420p[v{i}];[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
             for i in range(n)]
    graph = ";".join(parts) + ";" + "".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
    script = os.path.join(d, "join_graph.txt")
    open(script, "w").write(graph)
    cmd = ["ffmpeg", "-y"]
    for f in files:
        cmd += ["-i", f]
    cmd += ["-filter_complex_script", script, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out]
    subprocess.run(cmd, check=True, capture_output=True)
    log(f"✓ Final video ready ({duration(out):.0f} seconds)")


def worker():
    while True:
        fn, args = JOBS.get()
        BUSY[0] = True  # any job (scenes or joining) counts as work, so the page refreshes quickly
        try:
            fn(*args)
        except subprocess.CalledProcessError as e:
            log(f"✗ ffmpeg failed: {(e.stderr or b'').decode()[-300:]}")
        except Exception as e:
            log(f"✗ {e}")
        BUSY[0] = not JOBS.empty()
        if JOBS.empty():
            log("— idle —")


def split_story(text, n, p):
    chars = jload(CHARS, {})
    st = jload(SETS, DEFAULT_SETTINGS)
    system = ("Split the story into exactly N short video scenes. Reply with ONLY a JSON array, no commentary. Each item: "
              '{"name":"short_slug","characters":[ids from the list, only those visible],'
              '"action":"English description of what happens, the setting and camera, 1-2 sentences, never describe character looks",'
              '"narration":"narration in the same language as the story, 15-25 words, about 10 seconds spoken"}')
    cl = "\n".join(f"- {k}: {v['name']}" for k, v in chars.items())
    d = call("POST", "/v1/chat/completions", {"model": st["chat_model"], "messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": f"N = {n}\nCharacters:\n{cl}\n\nStory:\n{text}"}]}, timeout=180)
    arr = json.loads(re.search(r"\[.*\]", d["choices"][0]["message"]["content"], re.S).group(0))
    p["scenes"] = [{"id": f"s{i+1}", "name": x.get("name", f"scene{i+1}"),
                    "characters": [c for c in x.get("characters", []) if c in chars],
                    "action": x.get("action", ""), "narration": x.get("narration", "")} for i, x in enumerate(arr)]
    return p


def state(pname):
    files = sorted(glob.glob(os.path.join(PROJ, "*.json")), key=os.path.getmtime, reverse=True)
    projects = sorted(os.path.splitext(os.path.basename(f))[0] for f in files)
    name = safe(pname) if pname else (os.path.splitext(os.path.basename(files[0]))[0] if files else "story")
    p = jload(os.path.join(PROJ, name + ".json"), None) or new_project(name)
    extra = p.pop("characters_to_import", None)
    if extra:  # drop-in project files can bring their own characters
        lib = jload(CHARS, {})
        for k, v in extra.items():
            lib.setdefault(k, v)
        jsave(CHARS, lib)
        jsave(os.path.join(PROJ, name + ".json"), p)
    return {"characters": jload(CHARS, {}), "settings": {**DEFAULT_SETTINGS, **jload(SETS, {})}, "project": p,
            "projects": projects or [name], "models": MODELS, "has_key": bool(KEY)}


def media(pname):
    d = os.path.join(PROJ, safe(pname), "clips")  # read-only: do not create folders just by viewing
    out = {"files": {}, "full": 0}
    for f in glob.glob(os.path.join(d, "*_final.mp4")):
        out["files"][os.path.basename(f)[:-10]] = int(os.path.getmtime(f))
    full = os.path.join(os.path.dirname(d), "full.mp4")
    out["full"] = int(os.path.getmtime(full)) if os.path.exists(full) else 0
    return out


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
                with LOCK:
                    lines = list(LOG[-60:])
                self.send_json({"log": lines, "busy": not JOBS.empty() or BUSY[0], **media(q.get("project"))})
            elif u.path.startswith("/refs/"):
                import mimetypes
                _, _, proj, name = unquote(u.path).split("/", 3)
                path = os.path.join(PROJ, safe(proj), "refs", os.path.basename(name))
                self.serve_file(path, mimetypes.guess_type(path)[0] or "image/png")
            elif u.path.startswith("/files/"):
                _, _, proj, name = unquote(u.path).split("/", 3)
                path = os.path.join(PROJ, safe(proj), "full.mp4" if name == "full.mp4" else os.path.join("clips", os.path.basename(name)))
                self.serve_file(path)
            else:
                self.send_error(404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            path = urlparse(self.path).path
            if path == "/api/save":
                jsave(CHARS, body["characters"])
                jsave(SETS, body["settings"])
                p = body["project"]
                p["name"] = safe(p["name"])
                jsave(os.path.join(PROJ, p["name"] + ".json"), p)
                self.send_json({"ok": True})
            elif path == "/api/new":
                p = new_project(body["name"])
                target = os.path.join(PROJ, p["name"] + ".json")
                if os.path.exists(target):
                    return self.send_json({"error": f"A story named '{p['name']}' already exists. Pick it in the list, or choose another name."}, 400)
                jsave(target, p)
                self.send_json({"name": p["name"]})
            elif path == "/api/split":
                p = split_story(body["text"], int(body["count"]), body["project"])
                jsave(os.path.join(PROJ, safe(p["name"]) + ".json"), p)
                self.send_json({"project": p})
            elif path == "/api/generate":
                p = jload(os.path.join(PROJ, safe(body["project"]) + ".json"), {"scenes": []})
                ids = [body["scene"]] if body.get("scene") else [s["id"] for s in p["scenes"]]
                JOBS.put((run_scenes, (body["project"], ids, bool(body.get("force")))))
                self.send_json({"ok": True})
            elif path == "/api/enhance":
                self.send_json({"file": enhance(body["project"], body["image"], body["model"], body["prompt"])})
            elif path == "/api/stitch":
                JOBS.put((stitch, (body["project"],)))
                self.send_json({"ok": True})
            else:
                self.send_error(404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def serve_file(self, path, ctype="video/mp4"):
        if not os.path.isfile(path):
            return self.send_error(404)
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            a, b = rng[6:].split("-", 1)
            start, end, code = int(a or 0), int(b) if b else size - 1, 206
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


BUSY = [False]


def why(e):
    if isinstance(e, subprocess.CalledProcessError):
        return "ffmpeg: " + (e.stderr or b"").decode(errors="ignore")[-200:]
    return str(e)


def run_scenes(pname, ids, force):
    failed = []
    try:
        for sid in ids:
            for attempt in range(3):
                try:
                    make_scene(pname, sid, force and attempt == 0)
                    break
                except Exception as e:
                    if attempt == 2 or "photo not found" in str(e):
                        failed.append(sid)
                        log(f"✗ {sid} failed: {why(e)}")
                        break
                    log(f"… {sid}: problem ({why(e)[:150]}), trying again in 10 seconds")
                    time.sleep(10)
        if failed:
            log(f"✗ {len(failed)} scene(s) did not finish: {', '.join(failed)}. Click Generate all scenes to retry only those.")
        else:
            log("✓ All requested scenes finished")
    finally:
        pass


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Story Studio</title><style>
:root{--bg:#edf0f4;--panel:#fff;--ink:#18202c;--muted:#5d6878;--line:#d3dae4;--accent:#0e6e63;--warn:#a4262c;--soft:#e4f0ee}
@media (prefers-color-scheme:dark){:root{--bg:#141a22;--panel:#1c2430;--ink:#e8edf3;--muted:#9aa6b6;--line:#2d3848;--accent:#4cc2b2;--warn:#ff8a8f;--soft:#1f3a38}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 "Avenir Next","Noto Sans Kannada","Kohinoor Kannada","Segoe UI",system-ui,sans-serif}
header{display:flex;gap:10px;align-items:center;padding:12px 20px;background:var(--panel);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5;flex-wrap:wrap}
h1{font-size:18px;margin:0 12px 0 0;letter-spacing:.2px}h2{font-size:15px;margin:0 0 10px}
main{display:grid;grid-template-columns:340px 1fr;gap:18px;padding:18px 20px;align-items:start}
@media(max-width:900px){main{grid-template-columns:1fr}}
section{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
input,textarea,select{width:100%;font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:7px 9px}
textarea{resize:vertical;min-height:70px}label{display:block;color:var(--muted);font-size:13px;margin:8px 0 3px}
button{font:inherit;border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:6px;padding:7px 12px;cursor:pointer}
button.p{background:var(--accent);border-color:var(--accent);color:#fff}button.d{color:var(--warn)}button:disabled{opacity:.5;cursor:wait}
button:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.char{border:1px solid var(--line);border-radius:8px;padding:10px;margin-bottom:10px}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.scene{display:grid;grid-template-columns:1fr 300px;gap:16px;border-top:1px solid var(--line);padding:14px 0}
@media(max-width:1100px){.scene{grid-template-columns:1fr}}
.chips label{display:inline-flex;gap:5px;align-items:center;margin:2px 10px 2px 0;color:var(--ink)}.chips input{width:auto}
video{width:100%;border-radius:8px;background:#000;aspect-ratio:16/9}.ph{aspect-ratio:16/9;border:1px dashed var(--line);border-radius:8px;display:grid;place-items:center;color:var(--muted);font-size:13px}
#log{font:12px/1.5 ui-monospace,Menlo,monospace;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;max-height:180px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
.note{color:var(--muted);font-size:13px}.err{color:var(--warn)}
</style></head><body><header><h1>Story Studio</h1><div id="top" class="row" style="flex:1"></div></header>
<main><div id="left"></div><div id="right"></div></main>
<script>
const $=s=>document.querySelector(s),e=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let S,M={files:{},full:0},busy=false,lastAct=0;
async function api(p,b){const r=await fetch(p,b?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}:{});const j=await r.json();if(!r.ok||j.error)throw new Error(j.error||r.status);return j}
async function load(n){S=await api('/api/state'+(n?'?project='+encodeURIComponent(n):''));draw();poll()}
const save=()=>api('/api/save',{characters:S.characters,settings:S.settings,project:S.project});
async function act(fn){try{await fn()}catch(x){alert(x.message)}}
function opts(list,cur){const l=list.includes(cur)||!cur?list:[cur,...list];return l.map(m=>`<option ${m==cur?'selected':''}>${e(m)}</option>`).join('')}
function draw(){const P=S.project,c=S.characters,s=S.settings;
$('#top').innerHTML=`<select style="width:200px" onchange="act(()=>load(this.value))">${opts(S.projects,P.name)}</select>
<button onclick="act(newStory)">New story</button><span style="flex:1"></span>
<button onclick="act(async()=>{await save();flash('Saved')})">Save</button>
<button class="p" onclick="act(()=>gen(null,false))">Generate all scenes</button>
<button class="p" onclick="act(async()=>{await save();await api('/api/stitch',{project:S.project.name});lastAct=Date.now();poll()})">Make final video</button>`;
$('#left').innerHTML=`<section><h2>Characters</h2>${Object.entries(c).map(([k,v])=>`<div class="char"><div class="row"><input value="${e(v.name)}" oninput="S.characters['${k}'].name=this.value" style="flex:1"><button class="d" onclick="delChar('${k}')">Remove</button></div>
<label>Look (same words go into every scene)</label><textarea oninput="S.characters['${k}'].description=this.value">${e(v.description)}</textarea></div>`).join('')||'<p class="note">No characters yet. Add one to keep a face and outfit consistent.</p>'}
<button onclick="addChar()">Add character</button></section>
<section><h2>Models and voice</h2>${S.models.error?`<p class="err note">${e(S.models.error)}</p>`:''}${S.has_key?'':'<p class="err note">RAPIDROUTER_API_KEY is not set.</p>'}
<label>Video model</label><select onchange="S.settings.video_model=this.value">${opts(S.models.video,s.video_model)}</select>
<label>Extra video fields (JSON)</label><input value="${e(s.video_extra)}" oninput="S.settings.video_extra=this.value">
<label>Narration model</label><select onchange="S.settings.tts_model=this.value">${opts(S.models.tts,s.tts_model)}</select>
<div class="row"><div style="flex:1"><label>Voice</label><input value="${e(s.voice)}" oninput="S.settings.voice=this.value"></div><div style="flex:1"><label>Language</label><input value="${e(s.language)}" oninput="S.settings.language=this.value"></div></div>
<label>Model that splits stories</label><input value="${e(s.chat_model)}" oninput="S.settings.chat_model=this.value">
<label>Image model (beautifies photos)</label><input value="${e(s.image_model)}" oninput="S.settings.image_model=this.value">
<label>Beautify instructions</label><textarea style="min-height:110px" oninput="S.settings.enhance_prompt=this.value">${e(s.enhance_prompt)}</textarea></section>`;
$('#right').innerHTML=`<section><h2>Story</h2><label>Visual style (added to every prompt)</label><input value="${e(P.style)}" oninput="S.project.style=this.value">
<label>Full story text</label><textarea style="min-height:130px" oninput="S.project.story=this.value">${e(P.story)}</textarea>
<div class="row" style="margin-top:10px"><label style="margin:0">Scenes</label><input id="cnt" type="number" min="1" max="12" value="${P.scenes.length||4}" style="width:70px">
<button class="p" id="splitb" onclick="act(split)">Split story into scenes</button><span class="note">Replaces the scenes below.</span></div></section>
<section><h2>Scenes</h2>${P.scenes.map((x,i)=>sceneHtml(x,i)).join('')||'<p class="note">Split your story above, or the scenes will appear here.</p>'}
<button onclick="addScene()">Add scene</button></section>
<section><h2>Final video</h2><div id="full"></div></section>
<section><h2>Progress</h2><div id="log"></div></section>`;media()}
function sceneHtml(x,i){const c=S.characters;return `<div class="scene"><div><div class="row"><input value="${e(x.name)}" oninput="S.project.scenes[${i}].name=this.value" style="flex:1">
<button onclick="act(()=>gen('${x.id}',false))">Generate</button><button onclick="act(()=>gen('${x.id}',true))">Redo</button><button class="d" onclick="delScene(${i})">Remove</button></div>
<div class="chips">${Object.entries(c).map(([k,v])=>`<label><input type="checkbox" ${x.characters.includes(k)?'checked':''} onchange="tog(${i},'${k}',this.checked)">${e(v.name)}</label>`).join('')}</div>
<label>What happens (English, for the video model)</label><textarea oninput="S.project.scenes[${i}].action=this.value">${e(x.action)}</textarea>
<label>Narration</label><textarea lang="kn" oninput="S.project.scenes[${i}].narration=this.value">${e(x.narration)}</textarea>
<label>Photo file (optional, replaces the AI video; put it in the story's refs folder)</label><input value="${e(x.image||'')}" oninput="S.project.scenes[${i}].image=this.value">
${x.image?`<div class="row" style="margin-top:8px"><button onclick="act(()=>beautify(${i}))">Beautify photo with AI</button><span class="note">Makes a sharper, more beautiful version and switches this scene to it.</span></div>
<img alt="Scene photo" style="max-width:280px;border-radius:8px;margin-top:8px" src="/refs/${encodeURIComponent(S.project.name)}/${encodeURIComponent(x.image)}">`:''}</div><div id="m-${x.id}"></div></div>`}
function media(){if(!S)return;const n=S.project.name;S.project.scenes.forEach(x=>{const el=$('#m-'+x.id);if(!el)return;const t=M.files[x.id];
const k=el.dataset.t||'';if(String(t||'')===k)return;el.dataset.t=t||'';el.innerHTML=t?`<video controls preload="metadata" src="/files/${encodeURIComponent(n)}/${x.id}_final.mp4?t=${t}"></video>`:'<div class="ph">Not generated yet</div>'});
const f=$('#full');if(f&&f.dataset.t!=String(M.full)){f.dataset.t=M.full;f.innerHTML=M.full?`<video controls preload="metadata" src="/files/${encodeURIComponent(n)}/full.mp4?t=${M.full}"></video>`:'<p class="note">Generate every scene, then choose Make final video.</p>'}}
async function poll(){if(!S)return;const j=await api('/api/jobs?project='+encodeURIComponent(S.project.name));M=j;busy=j.busy;const l=$('#log');if(l){l.textContent=j.log.join('\n');l.scrollTop=1e6}media();clearTimeout(poll.t);poll.t=setTimeout(poll,busy||Date.now()-lastAct<15000?1500:5000)}
async function beautify(i){const x=S.project.scenes[i];await save();flash('Beautifying photo… this can take a minute.');
const r=await api('/api/enhance',{project:S.project.name,image:x.image,model:S.settings.image_model,prompt:S.settings.enhance_prompt});
x.image=r.file;await save();draw()}
async function gen(id,force){await save();await api('/api/generate',{project:S.project.name,scene:id,force});lastAct=Date.now();poll()}
async function split(){if(!S.project.story.trim())throw new Error('Paste the story text first.');const b=$('#splitb');b.disabled=true;b.textContent='Splitting…';
try{await save();const r=await api('/api/split',{project:S.project.name,text:S.project.story,count:$('#cnt').value});S.project=r.project;draw()}finally{b.disabled=false}}
function addChar(){const k=(prompt('Short id, e.g. old_man')||'').trim().replace(/\W+/g,'_').toLowerCase();if(!k)return;S.characters[k]={name:k.replace(/_/g,' '),description:''};draw()}
function delChar(k){if(confirm('Remove this character from the library?')){delete S.characters[k];S.project.scenes.forEach(s=>s.characters=s.characters.filter(c=>c!=k));draw()}}
function tog(i,k,on){const a=S.project.scenes[i].characters;S.project.scenes[i].characters=on?[...new Set([...a,k])]:a.filter(c=>c!=k)}
function addScene(){const n=S.project.scenes.length+1;S.project.scenes.push({id:'s'+Date.now().toString(36),name:'scene'+n,characters:[],action:'',narration:''});draw()}
function delScene(i){S.project.scenes.splice(i,1);draw()}
async function newStory(){const n=prompt('Name of the new story');if(!n)return;const r=await api('/api/new',{name:n});await save();await load(r.name)}
function flash(t){const l=$('#log');if(l)l.textContent=t}
load();
</script></body></html>"""

if __name__ == "__main__":
    seed()
    load_models()
    threading.Thread(target=worker, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", 8765), H)
    print("Story Studio running at http://127.0.0.1:8765  (Ctrl+C to stop)")
    threading.Timer(1, lambda: webbrowser.open("http://127.0.0.1:8765")).start()
    srv.serve_forever()
