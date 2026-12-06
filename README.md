# ReelStudio

ReelStudio (`story_studio.py`) turns a story into a narrated video. You define characters, split a story into scenes, generate a clip and a voice-over for each scene with [Rapid Router](https://rapidrouter.ai), and join everything into one final video. It runs as a small local web app.

## Requirements

- Python 3.8 or later
- [ffmpeg](https://ffmpeg.org/) (includes `ffprobe`)
- A Rapid Router API key

## Quick start

```bash
# 1. Install ffmpeg (once)
brew install ffmpeg            # macOS
# sudo apt install ffmpeg      # Debian/Ubuntu

# 2. Create a virtual environment and install the dependencies
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 3. Set your API key
export RAPIDROUTER_API_KEY=sk-rr-...

# 4. Start the studio
python3 story_studio.py
```

The studio opens at <http://127.0.0.1:8765>. Press `Ctrl+C` in the terminal to stop it.

## How to use it

1. **Characters:** add each character's look once. The same words go into every scene so faces and outfits stay consistent.
2. **Story:** paste the story, choose the number of scenes, and select **Split story into scenes**. Or select **Import…** to load scenes and prompts from a JSON file (see below).
3. **Scenes:** edit the action (English, for the video model) and the narration. Select **Generate** for one scene, or **Generate all scenes**.
4. **Final video:** when every scene shows **Ready**, select **Make final video**. You can play and download it on the page.

Select **Save** (or just generate) to keep your edits. The page warns you if you try to leave with unsaved changes.

## Prompts, takes and cost

**Prompt preview and options.** Open **Prompt preview and options** on any scene to see the exact text sent to the video model: the style, the character looks, the action, then your extras. You can:

- add **Extra details** that go after the action
- list **Things to avoid** (added to the prompt as "Avoid: …", because video models don't share one negative-prompt field)
- tick **Write the whole prompt myself** to replace the automatic prompt completely

Every finished take also remembers the prompt and model it was made with. Select **Prompt** under a take to see it, which makes a bad clip much easier to debug.

**Takes.** Video is hit or miss, so set **Takes** (1 to 4) on a scene, or **Takes per scene** for the whole story, and generate. Every take is shown side by side. Choose the best one with the radio button. That take is the one **Make final video** joins.

- The narration is made once and shared by all takes, so extra takes only cost extra video.
- Raising **Takes** later (for example from 2 to 3) and selecting **Generate** makes only the missing take.
- **Redo** throws away every take and starts again.
- Clips made with an earlier version of the studio become take 1 automatically.
- If you pick a different take after making the final video, the page tells you to make the final video again.
- Photo scenes always make one version, because a photo has nothing random in it.

**Cost and time.** The **Cost and time** box shows what **Generate all** would do right now, for example "4 scenes · 8 videos + 4 narrations · about 20 credits · about 12 min". It updates as you edit, and it only counts work that still has to be paid for (a saved job is resumed for free). **Redo** shows the estimate in its confirmation. Below it, **Spent so far** adds up every video and narration made for the story, including Redo and retries.

- **Credits:** the model list doesn't include prices, so enter your own rates under **Models and voice** (cost per video, cost per narration, and a unit name). Until you do, the box shows counts and time only.
- **Time:** the studio times every video it generates and uses the median of the last 20 for each model. Until it has timed one, it uses a rough 2.5 minute guess and says so. With `STUDIO_WORKERS` above 1, the estimate assumes scenes run in parallel.
- **Spent so far** starts counting from the first generation made with this version.

## Handling of duplicate clicks, failures and cancels

- A scene that is already queued or running can't be started again. A second click shows "already in progress" instead of an error.
- Every scene shows its live status: waiting, generating video, generating narration, assembling, ready, failed (with the reason), or cancelled.
- **Cancel** stops a scene. **Cancel all** stops everything for the story.
- Temporary problems (network, timeouts, rate limits, server errors) are retried up to three times. Problems you need to fix, such as a wrong API key, an empty prompt or invalid JSON in the settings, fail straight away with a clear message.
- A video that was already sent to Rapid Router is remembered. If you cancel, hit a timeout, or restart the studio, **Generate** resumes the same job instead of paying twice.
- Files are written to a temporary name first, so an interrupted run never leaves a half-made clip that looks finished.
- If the page loses contact with the server, it shows a banner and reconnects on its own.
- **Make final video** is blocked, with an explanation, while scenes are still generating or missing.

## Importing and exporting prompts

**Import…** accepts a JSON file in either shape:

```json
{
  "style": "Cinematic, warm golden light",
  "characters": {
    "old_man": { "name": "Old man", "description": "An elderly man in a white dhoti" }
  },
  "scenes": [
    {
      "name": "temple_morning",
      "characters": ["old_man"],
      "action": "The old man climbs the temple steps at sunrise. Slow push-in.",
      "narration": "Narration text in the language you set under Models and voice."
    }
  ]
}
```

or just a list of scenes (`[ { "name": ..., "action": ..., "narration": ... } ]`). The import creates a new story, and never overwrites an existing one. **Export** downloads the current story in the same format, with the characters it uses.

On first run, `characters.json` and `stories/*.json` in the folder you start from are also imported.

## Where your data lives

Everything is stored in `~/StoryStudio`:

```
~/StoryStudio/
  characters.json
  settings.json
  stats.json                measured generation times, used for estimates
  projects/
    <story>.json            the story, scenes and prompts
    <story>/clips/          every take, the chosen clip per scene, audio and saved job ids
    <story>/usage.json      how many videos and narrations were generated
    <story>/refs/           optional reference photos
    <story>/full.mp4        the final video
```

## Configuration

Set these environment variables before starting (all optional except the API key):

| Variable | Default | Purpose |
| --- | --- | --- |
| `RAPIDROUTER_API_KEY` | none | Your Rapid Router key (required to generate) |
| `STUDIO_HOST` | `127.0.0.1` | Address the page listens on |
| `STUDIO_PORT` | `8765` | Port the page listens on |
| `STUDIO_WORKERS` | `1` | Scenes generated at the same time. Raise it carefully, since providers may rate-limit you |
| `STUDIO_VIDEO_TIMEOUT` | `1200` | Seconds to wait for one video before stopping (the job is kept, so you can resume) |
| `STUDIO_NO_BROWSER` | unset | Set to `1` to skip opening the browser |

Example: `STUDIO_PORT=9000 STUDIO_WORKERS=2 python3 story_studio.py`

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| "RAPIDROUTER_API_KEY is not set" | Run `export RAPIDROUTER_API_KEY=...` in the same terminal, then restart |
| "401 … check that RAPIDROUTER_API_KEY is correct" | The key is wrong or revoked. Use a valid one and restart |
| "ffmpeg and ffprobe are not installed" | Install ffmpeg and make sure `ffmpeg -version` works in the terminal |
| "Cannot start on 127.0.0.1:8765" | Another copy is running. Close it, or set `STUDIO_PORT` |
| Model lists are empty | Check your key and connection, then select **Reload model lists** |
| A scene shows **Failed** | Read the reason on the scene, fix it, and select **Retry** |
| "The video is still processing after 20 minutes" | Select **Generate** later. The same job is resumed |
