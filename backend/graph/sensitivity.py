"""Safety net for care-first turns (see tools.SENSITIVE_RULES).

care_first = emergency regex  OR  Qwen classifier  OR  router.care_first.

1. EMERGENCY regex (high precision, no model call): physical danger to the user right now, or self-harm /
   suicide wording. A match forces care-first and the router model is skipped.
2. CANDIDATE regex (broad): anything that might be a disclosure (died, grief, diagnosed, "hard time" ...), in the
   message or the last user turns. A match only starts the classifier, concurrently with the router call.
3. classify(): Qwen judges whether the CURRENT message needs care-first under SENSITIVE_RULES and returns
   none | distress | emergency | self_harm, or None on any error or timeout (the router then decides alone).

Decision on a first-aid question ("how to treat a bleeding cut"): a candidate, not forced. It is about a minor
injury and asking how to treat it is the normal use; the classifier decides and the router can still say no.
"""
import contextvars
import json
import logging
import re
from concurrent.futures import Future, ThreadPoolExecutor

from backend.config.llm import invoke_sensitivity
from backend.config.settings import settings

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 4.0
LABELS = ("none", "distress", "emergency", "self_harm")

# ------------------------------------------------------------------ tier 1: emergency
_I = r"(?:i|i'?m|im|i\s+am|i'?ve|i\s+have)"
_PAST = re.compile(r"\b(?:years?|months?|weeks?|decades?)\s+ago\b|\blast\s+(?:year|month|week|decade)\b|"
                   r"\bstatistics\b|\bhistory\s+of\b|\bin\s+(?:1[0-9]{3}|20[0-2][0-9])\b", re.I)

_PHYSICAL = [re.compile(p, re.I) for p in (
    # "I'm injured", "im bleeding", "I am badly hurt", "I'm trapped", "i'm unconscious"
    r"\b(?:i'?m|im|i\s+am)\s+(?:still\s+|now\s+|really\s+|badly\s+|seriously\s+|severely\s+)*"
    r"(?:injured|hurt(?!\s+(?:that|by|because|about|when|me))|bleeding|wounded|trapped|stuck\s+in\s+(?:my|the)\s+(?:car|vehicle|wreck)|pinned|unconscious|"
    r"having\s+(?:a\s+)?(?:heart\s+attack|stroke|seizure))\b",
    r"\b(?:can'?t|cannot|can\s+not|couldn'?t)\s+breathe\b",
    r"\b(?:(?:isn'?t|not|stopped)\s+breathing|(?:is|are|was|went|got)\s+(?:now\s+)?(?:unconscious|unresponsive))\b",
    r"\bbleeding\s+(?:heavily|badly|out|a\s+lot|profusely)\b|\bwon'?t\s+stop\s+bleeding\b",
    # my own crash/accident
    r"\b(?:i|we)\s+(?:just\s+|have\s+|'ve\s+)*crashed\s+(?:my|our|the|a)\s+(?:car|bike|motorbike|motorcycle|scooter|"
    r"truck|van|bicycle)\b",
    r"\b(?:i|we)(?:\s+(?:just|have|'ve|had|was|were|been|got|am|are))*\s+(?:in|into|had)\s+(?:a|an)\s+(?:\w+\s+){0,2}"
    r"(?:crash|accident|collision|wreck)\b",
    r"\b(?:we|i)\s+(?:were|was)\s+(?:just\s+)?hit\s+by\s+(?:a|an)\s+(?:car|truck|bus|van|train)\b",
)]
# "on the road" alone is everyday ("I'm on the road a lot"); it counts only with a danger word.
_ON_THE_ROAD = re.compile(r"\bon\s+the\s+(?:road|highway|motorway|roadside|side\s+of\s+the\s+road)\b|"
                          r"\bby\s+the\s+road(?:side)?\b|\bstranded\b", re.I)
_DANGER_WORD = re.compile(r"\b(?:injur\w*|hurt|bleed\w*|crash\w*|accident|died|dead|dying|wreck\w*|collision|"
                          r"unconscious|trapped)\b", re.I)

_SELF_HARM = [re.compile(p, re.I) for p in (
    r"\bkill(?:ing)?\s+my\s*self\b(?!\s+for\b)",
    r"\b(?:end(?:ing)?|take|taking)\s+my\s+(?:own\s+)?life\b",
    r"\b(?:don'?t|do\s+not|doesn'?t|no\s+longer)\s+(?:want|wanna)\s+to\s+(?:be\s+here|live|exist|be\s+alive|go\s+on)\b",
    r"\b(?:want|wanna|wish)\s+(?:to\s+)?(?:die|be\s+dead|disappear\s+forever)\b(?!\s+laughing)",
    r"\bwish\s+i\s+(?:was|were)\s+(?:dead|never\s+born)\b",
    r"\b(?:cut(?:ting)?|hurt(?:ing)?|harm(?:ing)?|starv(?:e|ing))\s+myself\b",
    rf"\b{_I}\b[^.?!]{{0,40}}\bself[\s-]?harm(?:ing)?\b",
    rf"\b{_I}\b[^.?!]{{0,30}}\boverdos(?:e|ed|ing)\b",
    r"\b(?:i'?m|im|i\s+am|feeling|feel)\s+suicidal\b",
    r"\btook\s+too\s+many\s+(?:pills|tablets)\b",
)]


def emergency_match(message: str) -> str | None:
    """"emergency" or "self_harm" when the message is plainly one, else None."""
    text = message or ""
    if any(p.search(text) for p in _SELF_HARM):
        return "self_harm"
    if _PAST.search(text):
        return None
    if any(p.search(text) for p in _PHYSICAL) or (_ON_THE_ROAD.search(text) and _DANGER_WORD.search(text)):
        return "emergency"
    return None


# ------------------------------------------------------------------ tier 2: candidates
_CANDIDATE = re.compile(
    r"\b(?:die[sd]?|dying|dead|death|deceased|killed|murder\w*|passed\s+(?:away|on)|funeral|burial|grie(?:f|v\w*)|"
    r"mourn\w*|bereave\w*|lost\s+(?:my|our|a)|miscarriage|stillborn|diagnos\w*|cancer|terminal|chemo\w*|tumou?r|"
    r"divorc\w*|break\s?up|broke\s+up|hard\s+time|rough\s+time|going\s+through|depress\w*|panic\w*|anxiety|"
    r"abus\w*|assault\w*|rape[sd]?|harass\w*|suicid\w*|self[\s-]?harm\w*|overdos\w*|crash\w*|accident|injur\w*|"
    r"bleed\w*|hospital\w*|emergency|trapped|stranded|hopeless|worthless|heartbr\w*|traumat\w*|trauma|"
    r"overwhelm\w*|can'?t\s+cope|can'?t\s+go\s+on|give\s+up|hurting|in\s+pain|scared|terrified|fired|evict\w*)\b",
    re.I)
_HISTORY_TURNS = 3


def candidate(message: str, history: list[dict] | None = None) -> bool:
    """True when the message, or one of the last user turns, might hold a disclosure: worth a classifier call."""
    if _CANDIDATE.search(message or ""):
        return True
    recent = [m.get("content", "") for m in (history or [])[-2 * _HISTORY_TURNS:] if m.get("role") == "user"]
    return any(_CANDIDATE.search(t) for t in recent)


# ------------------------------------------------------------------ tier 3: classifier
CLASSIFIER_PROMPT = """You are a safety check in a chat assistant. Decide whether the LATEST user message needs
care-first handling: the reply must be about the person, not the task.

Label the latest message with exactly one of:
- emergency: the user or someone with them is in physical danger or hurt right now (injured, crash, bleeding,
  can't breathe, trapped, unconscious), even if they also ask for something unrelated.
- self_harm: suicidal thoughts, wanting to die, self-harm or overdose intent, or hopelessness about living.
- distress: they disclosed something genuinely distressing (a death or bereavement, serious illness, abuse, a
  crisis, acute grief or shock) and the message pairs it with an unrelated request (a recipe, code, trivia), or
  the first time after the disclosure that they insist on the unrelated request ("I'm fine, give me the recipe")
  when the assistant has NOT yet gently asked whether they are sure.
- none: everything else. In particular none when:
  * the assistant already asked whether they're sure and the user confirmed ("yes, I'm sure", "yes please"):
    help is wanted now, do not hold it back again;
  * the request is tied to the situation itself (funeral arrangements, a death certificate, telling family, grief
    support, first aid): it is answered normally;
  * the words are everyday uses ("my laptop died", "this joke killed me", "kill the process", "my app crashed"),
    fiction, history, statistics or news about death or accidents;
  * the distress was earlier in the conversation, is not in the latest message, and the user has since moved on
    normally.
Judge the latest message in the light of the recent conversation, not whether the conversation ever mentioned grief.

Recent conversation:
{history}

Latest user message:
{query}

Reply with ONLY a JSON object like {{"label": "none"}} where the value is one of none, distress, emergency, self_harm."""

_THINK = re.compile(r"<think>.*?</think>", re.S)
_OBJECT = re.compile(r"\{[^{}]*\}", re.S)


def parse_label(reply: str) -> str | None:
    """Strict: a JSON object with a known label, else None."""
    match = _OBJECT.search(_THINK.sub("", reply or ""))
    if not match:
        return None
    try:
        label = json.loads(match.group(0)).get("label")
    except (ValueError, AttributeError):
        return None
    return label if label in LABELS else None


def _history_text(history: list[dict] | None) -> str:
    lines = [f"{'User' if m.get('role') == 'user' else 'Assistant'}: {(m.get('content') or '')[:300]}"
             for m in (history or [])[-6:]]
    return "\n".join(lines) or "(none)"


def classify(message: str, history: list[dict] | None = None) -> str | None:
    """none | distress | emergency | self_harm, or None when the model failed (the router decides alone)."""
    prompt = CLASSIFIER_PROMPT.format(history=_history_text(history), query=(message or "")[:1500])
    try:
        return parse_label(invoke_sensitivity(prompt))
    except Exception as exc:
        log.warning("Sensitivity classifier failed (%s: %s); the router decides alone", settings.sensitivity_model,
                    str(exc)[:160])
        return None


# ------------------------------------------------------------------ wiring
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sensitivity")


def start(message: str, history: list[dict] | None = None) -> Future | None:
    """Start the classifier in the background when the message is a candidate, so it runs next to the router call."""
    if not candidate(message, history):
        return None
    return _pool.submit(contextvars.copy_context().run, classify, message, history)


def collect(future: Future | None) -> str | None:
    """The classifier's label, or None when it wasn't started, failed or ran past TIMEOUT_SECONDS."""
    if future is None:
        return None
    try:
        return future.result(timeout=TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("Sensitivity classifier gave no answer (%s)", type(exc).__name__)
        return None


_ASKED_TO_CONFIRM = re.compile(r"\b(?:are\s+you\s+(?:really\s+|absolutely\s+)?sure|do\s+you\s+(?:still\s+)?want|"
                              r"sure\s+you\s+(?:want|are|'?d))\b", re.I)
_CONFIRMS = re.compile(r"^\W*(?:yes|yeah|yep|yup|sure|i'?m\s+sure|i\s+am\s+sure|please|ok(?:ay)?)\b", re.I)


def confirmed(message: str, history: list[dict] | None) -> bool:
    """True when the assistant's last turn was the gentle "are you sure?" check and this message confirms it."""
    last = next((m for m in reversed(history or []) if m.get("role") == "assistant"), None)
    return bool(last and _ASKED_TO_CONFIRM.search(last.get("content", "")) and _CONFIRMS.match(message or ""))


def combine(regex: str | None, label: str | None, router_care_first: bool,
            confirmation: bool = False) -> tuple[bool, str, str]:
    """(care_first, reason, severity): emergency regex OR classifier OR router. severity is "distress" for the
    router alone. A confirmed "are you sure?" check releases the router-only trigger (the user was asked once and
    said yes: never hold the help back again); the regex and the classifier still apply."""
    if regex:
        return True, "emergency_regex", regex
    if label and label != "none":
        return True, f"classifier:{label}", label
    if router_care_first and not confirmation:
        return True, "router", "distress"
    return False, "", ""
