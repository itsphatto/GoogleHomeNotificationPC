"""Claude Code hook: answer Claude's questions by voice.

Runs as a PreToolUse hook on AskUserQuestion:
  1. Google Home reads the question and its options out loud.
  2. The PC microphone listens for your spoken answer.
  3. The answer is sent back to Claude.

If you say nothing, say "keyboard", or anything fails, the hook steps aside and the
normal question shows up in the terminal.

Manual test:
    .venv\\Scripts\\python.exe claude_voice_hook.py --demo
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import sys
from pathlib import Path

import pyaudio
import speech_recognition as sr

import notify_home as nh

LOG = logging.getLogger("claude_voice")

DEFAULTS = {
    "enabled": True,
    "listen_seconds": 8,        # how long to wait for you to START talking
    "max_answer_seconds": 15,   # longest answer it will record
    "retries": 1,               # extra tries if it didn't catch what you said
    "mic_name": None,           # e.g. "Microphone (Razer Seiren Mini)"; None = Windows default
    "mic_index": None,          # only used if mic_name is not set
    "speech_languages": ["en-US"],  # e.g. ["th-TH", "en-US"]: each answer is tried in every language
    "http_port": 8766,          # separate from the notification app's port
}

NUMBER_WORDS = {
    "1": 1, "one": 1, "first": 1, "won": 1,
    "2": 2, "two": 2, "second": 2, "to": 2, "too": 2,
    "3": 3, "three": 3, "third": 3, "tree": 3,
    "4": 4, "four": 4, "fourth": 4, "for": 4,
}
FILLER = {"option", "number", "the", "please", "choose", "pick", "select", "and", "i", "want", "say", "answer", "is"}
FALLBACK_WORDS = ("keyboard", "type it", "skip", "cancel", "never mind", "nevermind")
ORDINAL_SPOKEN = ["one", "two", "three", "four"]

# ---- Thai
THAI_CHARS = re.compile(r"[\u0E00-\u0E7F]")
THAI_NUMBERS = {"หนึ่ง": 1, "แรก": 1, "สอง": 2, "สาม": 3, "สี่": 4, "ห้า": 5, "หก": 6}
THAI_FILLER = ("ตัวเลือก", "ข้อ", "อันที่", "อัน", "ที่", "เลือก", "เอา", "ครับ", "ค่ะ", "คะ", "จ้ะ", "นะ", "และ", "กับ", "หมายเลข", "เบอร์")
THAI_FALLBACK = ("คีย์บอร์ด", "พิมพ์เอง", "ข้าม", "ยกเลิก")
# Common Thai answers -> English words that often appear in option labels.
THAI_WORDS = {
    "ใช่": "yes", "ได้": "yes", "โอเค": "ok", "ไม่ใช่": "no", "ไม่": "no",
    "ดำ": "black", "ขาว": "white", "แดง": "red", "เขียว": "green", "ฟ้า": "blue", "น้ำเงิน": "blue",
    "เหลือง": "yellow", "ชมพู": "pink", "ม่วง": "purple", "ส้ม": "orange", "เทา": "gray", "น้ำตาล": "brown",
}


def is_thai(text: str) -> bool:
    return bool(THAI_CHARS.search(text or ""))


def thai_numbers(text: str) -> list[int] | None:
    """'สอง', 'ข้อสอง', 'หนึ่งกับสาม' -> [2] / [1, 3]. None if it isn't just numbers."""
    rest = text.replace(" ", "")
    for f in THAI_FILLER:
        rest = rest.replace(f, "")
    found: list[int] = []
    while rest:
        for word, n in sorted(THAI_NUMBERS.items(), key=lambda kv: -len(kv[0])):
            if rest.startswith(word):
                found.append(n)
                rest = rest[len(word):]
                break
        else:
            return None
    return found or None


def thai_to_english(text: str) -> str:
    out = text
    for th, en in sorted(THAI_WORDS.items(), key=lambda kv: -len(kv[0])):
        out = out.replace(th, f" {en} ")
    return " ".join(out.split())


class FallBack(Exception):
    """Give up on voice and let the terminal show the question."""


def load_settings() -> tuple[dict, dict]:
    # Use the same config.json as the desktop app (it may live next to the .exe).
    try:
        shared = Path(nh.CONFIG_POINTER.read_text(encoding="utf-8").strip())
        if shared.exists():
            nh.CONFIG_PATH = shared
    except OSError:
        pass
    cfg = nh.load_config()
    voice = dict(DEFAULTS)
    voice.update(cfg.get("claude_voice") or {})
    return cfg, voice


# --------------------------------------------------------------------------- microphones

def _mme_inputs() -> list[tuple[int, str]]:
    """Input devices from the MME host API (one entry per real mic, stable names)."""
    pa = pyaudio.PyAudio()
    try:
        mme = next(i for i in range(pa.get_host_api_count())
                   if pa.get_host_api_info_by_index(i)["name"] == "MME")
        out = []
        for i in range(pa.get_device_count()):
            d = pa.get_device_info_by_index(i)
            if d["hostApi"] == mme and d["maxInputChannels"] > 0 and "Sound Mapper" not in d["name"]:
                out.append((i, d["name"]))
        return out
    finally:
        pa.terminate()


def list_microphones() -> list[str]:
    return [name for _, name in _mme_inputs()]


def resolve_mic(voice: dict) -> int | None:
    """Device numbers change after reboots, so look the mic up by name each time."""
    name = (voice.get("mic_name") or "").strip()
    if not name:
        return voice.get("mic_index")
    devices = _mme_inputs()
    for idx, dev in devices:
        if dev == name:
            return idx
    for idx, dev in devices:  # MME cuts names at 31 chars, so also allow partial matches
        if name.lower() in dev.lower() or dev.lower() in name.lower():
            return idx
    LOG.warning("Mic %r not found, using Windows default", name)
    return None


# --------------------------------------------------------------------------- speech

def speech_languages(voice: dict) -> list[str]:
    langs = voice.get("speech_languages") or [voice.get("speech_language") or "en-US"]
    return [langs] if isinstance(langs, str) else list(langs)


def listen(voice: dict) -> list[str]:
    """Record one answer and return what it sounded like in each language (empty list = nothing)."""
    r = sr.Recognizer()
    with sr.Microphone(device_index=resolve_mic(voice)) as source:
        r.adjust_for_ambient_noise(source, duration=0.4)
        try:
            audio = r.listen(source, timeout=voice["listen_seconds"],
                             phrase_time_limit=voice["max_answer_seconds"])
        except sr.WaitTimeoutError:
            LOG.info("  no speech started within %ss", voice["listen_seconds"])
            return []
    heard = []
    for lang in speech_languages(voice):
        try:
            text = r.recognize_google(audio, language=lang).strip()
            LOG.info("  %s: %r", lang, text)
            if text and text not in heard:
                heard.append(text)
        except sr.UnknownValueError:
            LOG.info("  %s: couldn't make out words", lang)
    return heard


def question_script(q: dict) -> str:
    labels = [o["label"] for o in (q.get("options") or [])]
    thai = is_thai(q["question"])
    text = f"Claude ถามว่า {q['question']}" if thai else f"Claude asks: {q['question']}"
    if labels:
        joiner = (" และ " if q.get("multiSelect") else " หรือ ") if thai else (" and " if q.get("multiSelect") else " or ")
        text += " " + (", ".join(labels[:-1]) + joiner + labels[-1] if len(labels) > 1 else labels[0]) + "?"
    return text + (" ตอบได้หลังคำถามจบ" if thai else " Answer after the question ends.")


PHRASES = {
    "sorry": {"en": "Sorry, I didn't catch that. Please say it again.", "th": "ขอโทษ ไม่ได้ยิน พูดอีกครั้งได้ไหม"},
    "none": {"en": "No answer heard. The question is on your screen.", "th": "ไม่ได้ยินคำตอบ คำถามอยู่บนหน้าจอแล้ว"},
    "got": {"en": "Got it: {}.", "th": "ได้เลย: {}"},
}


# --------------------------------------------------------------------------- matching

def match_options(heard: str, q: dict) -> list[str]:
    """Which options this reply picks (empty = none matched)."""
    labels = [o["label"] for o in (q.get("options") or [])]
    if not labels:
        return []
    picked: list[str] = []

    def add(n: int):
        if 1 <= n <= len(labels) and labels[n - 1] not in picked:
            picked.append(labels[n - 1])

    raw = heard.strip(" .!?")
    if is_thai(raw):
        nums = thai_numbers(raw)
        if nums:
            for n in nums:
                add(n)
            return picked
        # Thai part of the label said back ("ฟ้า (Blue)" <- "เอาสีฟ้าครับ")
        spoken = raw.replace(" ", "")
        for label in labels:
            thai_part = "".join(ch for ch in label if is_thai(ch))
            if thai_part and thai_part in spoken:
                picked.append(label)
        if picked:
            return picked
        raw = thai_to_english(raw)  # "สีฟ้า" -> "สี blue"

    text = raw.lower()
    tokens = re.findall(r"[a-z0-9']+", text)

    # "two", "option two", "one and three"
    core = [t for t in tokens if t not in FILLER]
    if core and all(t in NUMBER_WORDS for t in core):
        for t in core:
            add(NUMBER_WORDS[t])
        return picked

    for label in labels:  # the label itself was said (or its English part, for "ฟ้า (Blue)")
        latin = " ".join(re.findall(r"[a-z0-9']+", label.lower()))
        if label.lower() in text or (latin and re.search(rf"{re.escape(latin)}", " ".join(tokens))):
            picked.append(label)
    if not picked and tokens:
        latin = " ".join(tokens)
        def latin_of(l: str) -> str:
            return " ".join(re.findall(r"[a-z0-9']+", l.lower())) or l.lower()
        best = max(labels, key=lambda l: difflib.SequenceMatcher(None, latin_of(l), latin).ratio())
        # Short replies ("bee" for "Blue") are usually a clipped option, so match them more loosely.
        threshold = 0.5 if len(tokens) <= 2 else 0.75
        if difflib.SequenceMatcher(None, latin_of(best), latin).ratio() >= threshold:
            picked.append(best)
    return picked


def match_answer(heard: str | list[str], q: dict) -> str:
    """Pick options from what was heard (tries every language's version); otherwise return the words."""
    versions = [heard] if isinstance(heard, str) else list(heard)
    for v in versions:
        low = v.lower()
        if any(w in low for w in FALLBACK_WORDS) or any(w in v for w in THAI_FALLBACK):
            raise FallBack("user asked for keyboard")
    for v in versions:
        picked = match_options(v, q)
        if picked:
            return ", ".join(picked if q.get("multiSelect") else picked[:1])
    return versions[0]  # free-text answer ("Other"), in the first language


# --------------------------------------------------------------------------- flow

def ask_by_voice(questions: list[dict], speaker: nh.Speaker, voice: dict) -> dict[str, str]:
    ui = "th" if speech_languages(voice)[0].lower().startswith("th") else "en"
    base_lang = speaker.cfg.get("language", "en")

    def say(text: str, lang: str):
        speaker.cfg["language"] = lang  # safe: we wait for each clip before the next
        speaker.say(text)
        speaker.q.join()

    def ui_lang() -> str:
        return "th" if ui == "th" else base_lang

    answers: dict[str, str] = {}
    for q in questions:
        say(question_script(q), "th" if is_thai(q["question"]) else base_lang)

        heard: list[str] = []
        for attempt in range(1 + int(voice["retries"])):
            heard = listen(voice)
            LOG.info("Heard: %r", heard)
            if heard:
                break
            if attempt < int(voice["retries"]):
                say(PHRASES["sorry"][ui], ui_lang())
        if not heard:
            say(PHRASES["none"][ui], ui_lang())
            raise FallBack("nothing heard")

        answer = match_answer(heard, q)
        answers[q["question"]] = answer
        say(PHRASES["got"][ui].format(answer), "th" if (ui == "th" or is_thai(answer)) else base_lang)
    return answers


def build_output(answers: dict[str, str]) -> dict:
    lines = "\n".join(f'- "{q}" -> "{a}"' for q, a in answers.items())
    reason = (
        "The user answered by voice through their Google Home (they may be away from the keyboard). "
        "These are the user's real answers. Continue with them and do not ask the same question again:\n"
        + lines
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(nh.ROOT / "claude_voice.log", encoding="utf-8")],
    )
    demo = "--demo" in sys.argv
    if demo:
        payload = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [{
            "question": "Which color should the button be?",
            "header": "Color",
            "multiSelect": False,
            "options": [{"label": "Blue", "description": ""}, {"label": "Green", "description": ""}],
        }]}}
    else:
        # Claude sends UTF-8; Windows would otherwise decode it as cp1252 and garble Thai.
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))

    cfg, voice = load_settings()
    if not voice["enabled"]:
        return 0
    tool_input = payload.get("tool_input") or {}
    LOG.info("Hook called: %s", payload.get("tool_name"))
    # Claude Code's AskUserQuestion sends a list; Breeze's ask_user sends one question.
    questions = tool_input.get("questions") or ([tool_input] if tool_input.get("question") else [])
    if not questions:
        return 0

    try:
        speak_cfg = dict(cfg, http_port=voice["http_port"])
        nh.start_audio_server(speak_cfg["http_port"])
        answers = ask_by_voice(questions, nh.Speaker(speak_cfg), voice)
    except FallBack as exc:
        LOG.info("Falling back to terminal: %s", exc)
        return 0
    except Exception:
        LOG.exception("Voice Q&A failed; falling back to terminal")
        return 0

    out = build_output(answers)
    LOG.info("Answers: %s", answers)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
