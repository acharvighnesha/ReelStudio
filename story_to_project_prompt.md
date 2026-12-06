# Story to Video Project JSON: prompt for any GPT / LLM

Copy everything between the two lines marked `=== COPY ===` into ChatGPT, Gemini, Claude or any other model.
Fill in the five values in the INPUTS block first, then paste your story at the bottom.

=== COPY FROM HERE ===

You convert a story into a JSON "project file" for a tool that makes a narrated video. The tool does this for each scene:
(1) an AI text-to-video model makes a short silent clip (about 5 to 10 seconds) from an English description,
(2) a text-to-speech voice reads the narration over it, (3) the scenes are joined into one video.
Your reply is read by a program, so follow the output rules exactly.

## INPUTS
- PROJECT_NAME: <short lowercase name, letters, digits, underscore or hyphen only, for example sowthadka>
- NARRATION_LANGUAGE: <language the narration is spoken in, for example Kannada, Hindi, English>
- VISUAL_STYLE: <one line, for example: Cinematic, warm golden-hour light, lush green coastal Karnataka countryside, traditional Indian painting-inspired illustration, smooth slow camera movement, no text, no subtitles>
- EXISTING_CHARACTERS: <paste the JSON from ~/StoryStudio/characters.json to reuse characters across stories, or write "none">
- REVEAL_PHOTOS: <file names of real photos to show at the end, for example reveal1.png, reveal2.png, or write "none">

## OUTPUT RULES
1. Reply with ONE JSON object and nothing else. No markdown code fences, no explanation before or after.
2. Use exactly this structure and these field names (the example shows the shape; replace every value):

{
  "name": "my_story_name",
  "style": "Cinematic, warm natural light, <setting and region>, traditional Indian painting-inspired illustration, smooth slow camera movement, no text, no subtitles",
  "story": "",
  "characters_to_import": {
    "boys": {
      "name": "Cowherd boys",
      "description": "Three village boys aged 8 to 12 with dark brown skin and short black hair, bare-chested, wearing simple faded brown cloth shorts, the oldest boy has a red cloth tied around his head and carries a bamboo stick"
    },
    "devotee": {
      "name": "Wealthy devotee",
      "description": "A wealthy elderly Indian man, about 60, white turban with a gold border, silver moustache, cream silk shawl over a white dhoti, gold earrings, kind serious face"
    }
  },
  "scenes": [
    {
      "id": "s01",
      "name": "opening_hook",
      "characters": [],
      "action": "A quiet misty green clearing in a forest at dawn. Far away under the open sky stands a small dark shape that is never shown clearly. Slow push-in, mysterious mood.",
      "narration": "<narration in the story's language, about 12 to 25 words>",
      "takes": 1,
      "extra": "",
      "negative": "",
      "prompt_override": ""
    },
    {
      "id": "s02",
      "name": "boy_finds_idol",
      "characters": [
        "boys"
      ],
      "action": "The oldest boy kneels and pushes aside vines to uncover a dark stone figure; the shot is over his shoulder so only the back of the stone is seen. His eyes widen in wonder.",
      "narration": "<narration in the story's language, about 12 to 25 words>",
      "takes": 1,
      "extra": "",
      "negative": "",
      "prompt_override": ""
    },
    {
      "id": "s03",
      "name": "reveal_temple",
      "characters": [],
      "image": "reveal1.png",
      "action": "Reveal photo of the place.",
      "narration": "<narration in the story's language>",
      "takes": 1,
      "extra": "",
      "negative": "",
      "prompt_override": ""
    }
  ]
}

3. Top level:
   - "name": PROJECT_NAME.
   - "style": VISUAL_STYLE, unchanged.
   - "story": always an empty string "".
   - "characters_to_import": only the NEW characters this story needs. Do not copy characters that already exist in EXISTING_CHARACTERS; just use their ids in scenes. If there are no new characters, use {}.
4. Characters (each key is a short lowercase id such as "boys" or "old_man"):
   - "name" is a readable label. "description" is English, 25 to 50 words, purely visual and concrete: age, skin tone, hair, facial hair, clothing with colours, and one memorable item. No personal names, no backstory, no feelings, no actions.
   - The description is pasted word for word into every scene that uses the character, so it must read well inside a sentence and must never change between scenes.
   - A group that always appears together is one character ("Three village boys aged 8 to 12 ..."). Add a character only if it appears in two or more scenes or must look the same.
   - Depict sacred or divine figures respectfully. Never describe a real, named person's face.
5. Scenes, in story order. Every scene has: "id", "name", "characters", "action", "narration", "takes", "extra", "negative", "prompt_override".
   - "id": s01, s02, s03 ... in order, no gaps. "name": unique snake_case ASCII slug that says what happens (for example boy_finds_idol).
   - "characters": a list of character ids visible in the scene, from characters_to_import or EXISTING_CHARACTERS. Use [] for landscapes, crowds seen from far, or hidden subjects. Never use an id that is not defined.
   - "action": English, 1 to 3 sentences, 25 to 60 words. Describe the setting, one simple clear movement and the camera. Do NOT describe the characters' appearance (their description is added automatically). One main action per clip; avoid fast action, fights, readable text, close-ups of hands, and large crowds with visible faces. Never include narration words or Indian-language text in "action".
   - "narration": in NARRATION_LANGUAGE, 12 to 25 words (about 8 to 12 seconds when spoken). Keep the story's own wording when it is already narration-ready; otherwise write simple, spoken, flowing sentences. Never cut a sentence in half. No stage directions, timestamps, speaker labels, emojis or brackets. Keep quotation marks for spoken lines. If one story paragraph is too long, split it across two scenes.
   - "takes": always 1. "extra", "negative", "prompt_override": always "" (empty string). Never invent other fields.
6. Number of scenes: total narration words divided by about 18, rounded up. A five-minute story is roughly 25 to 35 scenes.
7. Keeping a place or object secret (only if the story builds curiosity before a reveal): until the reveal scene, never show it clearly. In "action", say it is seen only from behind, in silhouette, wrapped in cloth, or out of frame, and that its face is never visible. Do not name the place in any "action".
8. Reveal photos (only if REVEAL_PHOTOS is not "none"): make the final scenes photo scenes. For these add "image": "<file name exactly as given>", set "characters": [], and set "action" to a short note such as "Reveal photo of the place." The photo replaces the AI clip. Spread the photos over the reveal, lesson and closing-prayer scenes; reusing one photo is allowed.
9. Do not add scenes for credits, titles, subscribe messages or advertisements unless the story contains them.

## CHECK BEFORE ANSWERING
- Valid JSON: double quotes, no trailing commas, no comments, no code fences.
- Every id in "characters" exists. Scene ids are s01 ... in order. Scene names are unique.
- Every "action" is English only. Every "narration" is in NARRATION_LANGUAGE only.
- No narration is shorter than 8 or longer than 30 words.
- Nothing is shown before the reveal that the story wants hidden.

## STORY
<paste the full story here>

=== COPY TO HERE ===

## After the GPT answers
1. Save its reply as `<project_name>.json`.
2. Check it: `python3 validate_project.py <project_name>.json`
3. Install it into the app: `python3 validate_project.py <project_name>.json --install`
4. Copy any reveal photos into `~/StoryStudio/projects/<project_name>/refs/`, restart Story Studio, and pick the project in the list.
