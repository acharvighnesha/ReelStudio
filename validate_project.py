#!/usr/bin/env python3
"""
Check a project JSON written by a GPT before you spend money generating it.

  python3 validate_project.py my_story.json              check only
  python3 validate_project.py my_story.json --install    check, then copy into ~/StoryStudio/projects
  python3 validate_project.py my_story.json --install --force    overwrite an existing story of that name

Exit code 0 = no errors (warnings are fine), 1 = errors found.
"""
import json, os, re, shutil, sys

ROOT = os.path.expanduser("~/StoryStudio")
INDIC = re.compile(r"[\u0900-\u0DFF]")          # Devanagari ... Sinhala: must not appear in English fields
FIELDS = {"id", "name", "characters", "action", "narration", "image", "takes", "extra", "negative", "prompt_override"}
errors, warnings = [], []


def err(m): errors.append(m)
def warn(m): warnings.append(m)


def load(path):
    text = open(path, encoding="utf-8").read().strip()
    if text.startswith("```") or not text.startswith("{"):
        warn("The file had text or code fences around the JSON; they were removed for this check. Save the cleaned version before installing.")
        a, b = text.find("{"), text.rfind("}")
        if a < 0 or b < 0:
            sys.exit("No JSON object found in the file.")
        text = text[a:b + 1]
    try:
        return json.loads(text), text
    except json.JSONDecodeError as e:
        sys.exit(f"Not valid JSON: {e}")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    path = args[0]
    p, clean_text = load(path)

    for k in ("name", "style", "scenes"):
        if k not in p:
            err(f"Missing top-level field '{k}'.")
    name = str(p.get("name", ""))
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", name):
        err(f"'name' must use only letters, digits, underscore or hyphen (got '{name}').")
    if str(p.get("story", "")).strip():
        warn("'story' is not empty. It is only a notes box in the app; the scenes are what get generated.")
    if "<<" in json.dumps(p, ensure_ascii=False) or "<" in str(p.get("style", "")):
        err("Placeholder text like <...> is still in the file. Replace it.")

    # characters: new ones in this file + the app's shared library
    new = p.get("characters_to_import") or {}
    if not isinstance(new, dict):
        err("'characters_to_import' must be an object {} (use {} when there are none).")
        new = {}
    lib, lib_found = {}, False
    try:
        lib = json.load(open(os.path.join(ROOT, "characters.json"), encoding="utf-8"))
        lib_found = True
    except Exception:
        pass
    unverified = set()
    known = set(new) | set(lib)
    for cid, c in new.items():
        if not re.fullmatch(r"[a-z0-9_]+", cid):
            err(f"Character id '{cid}' should be lowercase letters, digits and underscore.")
        if not isinstance(c, dict) or not str(c.get("name", "")).strip() or not str(c.get("description", "")).strip():
            err(f"Character '{cid}' needs a non-empty name and description.")
            continue
        n = len(c["description"].split())
        if not 15 <= n <= 70:
            warn(f"Character '{cid}' description has {n} words (25 to 50 works best).")
        if INDIC.search(c["description"]):
            err(f"Character '{cid}' description must be English.")
        if cid in lib:
            warn(f"Character '{cid}' already exists in your library; the app keeps your existing version.")

    scenes = p.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        sys.exit("\n".join(["ERROR: 'scenes' must be a non-empty list."] + errors))
    ids, names, words, photos = set(), set(), 0, set()
    for i, s in enumerate(scenes, 1):
        tag = f"scene {i} ({s.get('id', '?')})"
        for k in ("id", "name", "characters", "action", "narration"):
            if k not in s:
                err(f"{tag}: missing '{k}'.")
        for k in s:
            if k not in FIELDS:
                warn(f"{tag}: unknown field '{k}' (the app will ignore it).")
        sid, nm = str(s.get("id", "")), str(s.get("name", ""))
        if sid in ids: err(f"{tag}: duplicate id.")
        if nm in names: err(f"{tag}: duplicate name '{nm}'.")
        ids.add(sid); names.add(nm)
        if sid != f"s{i:02d}" and not re.fullmatch(r"s\d+", sid):
            warn(f"{tag}: id is not in the s01, s02 ... pattern.")
        chars = s.get("characters", [])
        if not isinstance(chars, list):
            err(f"{tag}: 'characters' must be a list.")
            chars = []
        for c in chars:
            if c not in known:
                if lib_found:
                    err(f"{tag}: character '{c}' is not defined (not in this file or in ~/StoryStudio/characters.json).")
                else:
                    unverified.add(c)
        act, nar = str(s.get("action", "")), str(s.get("narration", ""))
        if INDIC.search(act):
            err(f"{tag}: 'action' contains non-English text; it must be English for the video model.")
        if not s.get("image"):
            n = len(act.split())
            if n < 12: warn(f"{tag}: 'action' is only {n} words; the video may be vague.")
            if n > 90: warn(f"{tag}: 'action' is {n} words; very long prompts are often ignored.")
        else:
            photos.add(s["image"])
        if not nar.strip():
            err(f"{tag}: narration is empty.")
        else:
            w = len(nar.split()); words += w
            if w > 45: err(f"{tag}: narration is {w} words (about {w / 2:.0f} seconds). Split it into two scenes.")
            elif w > 30: warn(f"{tag}: narration is {w} words (about {w / 2:.0f} seconds). Long for one clip.")
            elif w < 6: warn(f"{tag}: narration is only {w} words.")
        if s.get("takes", 1) != 1: warn(f"{tag}: 'takes' should be 1.")
        if any(s.get(k) for k in ("extra", "negative", "prompt_override")):
            warn(f"{tag}: extra/negative/prompt_override are not empty; check this is intended.")

    if unverified:
        warn(f"No character library found at {ROOT}/characters.json, so these ids could not be checked: {', '.join(sorted(unverified))}. "
             "Run this on the computer where Story Studio is installed.")
    indic_scenes = [s for s in scenes if INDIC.search(str(s.get("narration", "")))]
    if len(indic_scenes) > len(scenes) / 2:
        for s in scenes:
            if s not in indic_scenes and str(s.get("narration", "")).strip():
                warn(f"scene {s.get('id', '?')}: narration is not in the same script as most scenes. Check the language.")
    secs = words / 2
    print(f"Story: {name} | {len(scenes)} scenes | {words} narration words | about {secs / 60:.1f} minutes of speech")
    print(f"New characters: {', '.join(new) or 'none'} | photo scenes: {len(photos)} ({', '.join(sorted(photos)) or 'none'})")
    refs = os.path.join(ROOT, "projects", name, "refs")
    for ph in sorted(photos):
        if not os.path.exists(os.path.join(refs, ph)):
            warn(f"Photo '{ph}' is not in {refs} yet. Copy it there before generating.")
    for w in warnings: print("  warning:", w)
    for e in errors: print("  ERROR:  ", e)
    if errors:
        print(f"\n{len(errors)} error(s). Fix them (or ask the GPT to fix the lines above), then run again.")
        sys.exit(1)
    print("\nLooks good." + ("" if warnings else " No warnings."))

    if "--install" in sys.argv:
        dest = os.path.join(ROOT, "projects", name + ".json")
        if os.path.exists(dest) and "--force" not in sys.argv:
            sys.exit(f"{dest} already exists. Use --force to overwrite it, or change 'name'.")
        os.makedirs(refs, exist_ok=True)
        open(dest, "w", encoding="utf-8").write(json.dumps(json.loads(clean_text), ensure_ascii=False, indent=2))
        print(f"Installed: {dest}\nPhotos go in: {refs}\nNow restart Story Studio and pick '{name}' in the story list.")


main()
