"""LangGraph nodes for the multi-user agentic RAG workflow."""

import logging
import re
import time
import uuid
from typing import Literal

from pydantic import BaseModel, Field

from backend.config.llm import consume_backup_flag
from backend.config.settings import settings
from backend.evaluation import citations
from backend.evaluation.evaluator import evaluate_answer, grade_documents
from backend.evaluation.reviewer import verified_decision
from backend.graph import doc_reference, guards, sensitivity
from backend.graph.state import AgentState
from backend.documents import rag as doc_rag
from backend.tools import direct_answer, greeting, rag, web_search
from backend.tools import history_to_text, memories_for_decision, memory_lines, today

log = logging.getLogger(__name__)

HIERARCHY = ("rag", "direct", "web_search")

SOURCE_NAMES = {
    "rag": "your documents",
    "web_search": "a web search",
    "direct": "the model's own knowledge",
}

BACKUP_NOTICE = (
    "The main model's free usage limit was reached, so this answer was "
    "written by the lighter model and may be less detailed."
)

UNVERIFIED_NOTICE = (
    "This answer couldn't be automatically checked against its sources "
    "(the checking model was unavailable), so verify important details."
)

NO_DOCS_NOTICE = (
    "You asked for an answer from your uploaded documents, but no documents "
    "are available. I will try answering from the model's own knowledge "
    "instead; this answer will not be document-grounded."
)

FALLBACK_NOTICES = {
    ("rag", "web_search"): (
        "Information matching your question wasn't found in your documents, "
        "so it was resolved with a web search."
    ),
    ("rag", "direct"): (
        "Information matching your question wasn't found in your documents, "
        "so this answer comes from the model's own knowledge."
    ),
    ("web_search", "rag"): (
        "The web search didn't return usable results, so your documents "
        "were searched instead."
    ),
    ("web_search", "direct"): (
        "The web search didn't return a sufficiently reliable answer, "
        "so this answer comes from the model's own knowledge."
    ),
    ("direct", "web_search"): (
        "The model's own knowledge wasn't sufficient, so this was resolved "
        "with a web search."
    ),
    ("direct", "rag"): (
        "The model's own knowledge wasn't sufficient, so your documents "
        "were searched."
    ),
}


def _step(node: str, detail: str, **data) -> dict:
    """Create a trace step for the UI."""
    return {
        "id": uuid.uuid4().hex[:12],
        "node": node,
        "detail": detail,
        "data": data,
    }


def _with(items: list | None, item) -> list:
    """Append an item to a list only if it is not already present."""
    items = list(items or [])
    return items if item in items else items + [item]


def _normalize_query(query: str) -> str:
    """Normalize whitespace for query comparison."""
    return " ".join((query or "").split())


def _query_key(query: str) -> str:
    """Create a case-insensitive comparison key."""
    return _normalize_query(query).casefold()


def _notices_after_writing(state: AgentState) -> list[str]:
    """Preserve notices and include the backup-model notice when applicable."""
    notices = list(state.get("notices", []))

    if consume_backup_flag() and BACKUP_NOTICE not in notices:
        notices.append(BACKUP_NOTICE)

    return notices


def _source_order(state: AgentState) -> tuple[str, ...]:
    """Choose fallback order while respecting the requested source."""
    preference = state.get("source_preference", "auto")

    if preference == "web":
        # The requested web source is tried first. If it fails, use documents
        # where available, then model knowledge.
        return ("web_search", "rag", "direct")

    if preference == "documents":
        return ("rag", "direct", "web_search")

    if preference == "model_knowledge":
        return ("direct", "rag", "web_search")

    # Auto mode follows the default hierarchy.
    return HIERARCHY


def next_source(state: AgentState) -> str | None:
    """Return the next eligible source that has not been tried."""
    tried = set(state.get("tried_sources", []))
    docs_available = bool(state.get("doc_names"))

    for source in _source_order(state):
        if source == "rag" and not docs_available:
            continue

        if source not in tried:
            return source

    return None


# ============================================================
# 1. Intake router
# ============================================================

class Route(BaseModel):
    # Kept short: the rules live in ROUTER_PROMPT. These descriptions are sent with every message too (in the
    # output schema), and used to repeat the prompt (~240 tokens).
    message_type: Literal["small_talk", "information_request"] = Field(description="See MESSAGE TYPE.")
    # Kept in full: with only "See SOURCE." here, questions about the uploaded projects went to model knowledge
    # 3 times in 5 (5/5 to the documents with this description).
    source_preference: Literal["auto", "documents", "web", "model_knowledge"] = Field(
        description="documents for questions about uploaded material, web for current or explicitly online "
                    "information, model_knowledge for ordinary self-contained questions, auto only when the source "
                    "genuinely cannot be determined.")
    reasoning: str = Field(description="One short sentence.")
    query_is_clear: bool = Field(description="False if still vague or ambiguous given the conversation.")
    standalone_query: str = Field(description="See STANDALONE QUERY.")
    confidence: Literal["high", "medium", "low"] = Field(description="Your confidence in this classification.")
    confidence_required: bool = Field(description="See FACT CHECK.")
    # A field of its own, not a third MESSAGE TYPE: every wording of it in the prompt moved other cases (2026-11-15,
    # "what's the meaning of life" went to small talk 5 times in 5).
    care_first: bool = Field(default=False, description="See CARE FIRST.")
    document_action: bool = Field(
        default=False,
        description="True when the user asks you to do something to their uploaded documents or document tasks: "
                    "rename or retitle, edit, replace, append or fix text, undo a change, queue or cancel tasks, "
                    "export, download or convert, list them, or which were renamed. False for questions about "
                    "what a document says, and for summaries.")


ROUTER_PROMPT = """You are the intake step of a research assistant. Classify the latest user message; do not
answer it. Today is {today}.

MESSAGE TYPE
- small_talk: no information need: greetings, thanks, goodbyes, casual chat, the user sharing something about
  themselves, and questions about the assistant itself ("who are you?", "what can you do?"). A statement or
  question about the user's uploaded documents ("there is only one document", "did my file go through?") is
  NOT small talk: it is an information_request.
- information_request: everything else, including follow-ups, coding, calculations, how-tos, and challenges
  such as "why?" or "are you sure?" that ask for clarification or verification.

SOURCE
- model_knowledge: explanations, coding, calculations, reasoning, opinions, general questions, and follow-ups
  answerable without external information.
- documents: the user wants their uploaded material. They say so ("according to my documents", "in my
  notes"), name an uploaded file, refer to a document, report or paper as if you have it ("the audit report",
  "the thesis"; file names may not match), or ask about details only their files could contain ("what does
  section 2 say?", "what dataset did the project use?"). Not merely because documents exist.
- web: current, recent, time-sensitive, or explicitly online information. Not merely because it is factual.
- auto: only when the source genuinely cannot be determined.
A follow-up needs the source its topic needs ("who scored?" after a question about yesterday's match: web).
Facts already established in the conversation or memories need no search.

FACT CHECK (confidence_required)
- true: verifiable facts, numbers, historical or scientific claims, current information.
- false: opinions, philosophy, creative or hypothetical reasoning, "what do you think".

CARE FIRST (care_first)
Read the whole recent conversation. care_first is true when the user has disclosed something genuinely
distressing (a death, serious illness, self-harm or suicidal thoughts, abuse, a crisis, acute grief) and the
reply must be about the person, not the task:
- the message pairs the distress with an unrelated request (a recipe, code, trivia): true;
- earlier in the conversation they disclosed it and the assistant has NOT yet asked whether they're sure, and
  now they say they're fine or ask for the unrelated request again (even firmly: "I'm fine, give me the
  recipe"): true, this turn is the one gentle check;
- the message is a self-harm or suicide signal, with or without a request: true;
- the assistant already asked whether they're sure and they confirmed ("yes, I'm sure", "yes, please"), or the request is tied to the situation itself
  (funeral arrangements, a death certificate, telling family, grief support): false, answer it normally.
False for everything else, including everyday uses of the words ("my laptop died", "that joke killed me",
"kill the process on port 8000", fiction or history about death). When care_first is true, still set
standalone_query to the full message including the disclosure; the source does not matter.

STANDALONE QUERY
Rewrite the latest message only as much as needed to be self-contained, resolving references from the
conversation. Keep its intent, language, names, dates and numbers; never add facts or context you don't have.

{recent_change}Uploaded documents ({doc_count}): {doc_names}

Persistent user memories:
{memories}

Recent conversation:
{history}

Latest user message:
{query}
"""


# The user plainly asks for their own material: "according to my documents", "check my files", "the paper I
# uploaded", "from the uploaded report". The small model sometimes missed this and answered from its own knowledge
# with high confidence (so the review was skipped); an explicit request is too clear to leave to a guess.
_DOC_NOUN = r"(?:documents?|docs|files?|pdfs?|notes|uploads?|papers?|reports?|slides|materials?)"
_MINE = r"(?:my|our|the\s+uploaded|my\s+uploaded|our\s+uploaded)\s+(?:own\s+)?"
_DOC_REQUEST = re.compile(
    # reading from them: "according to my documents", "check my files", "look in my notes", "from the uploaded paper"
    rf"\b(?:according\s+to|based\s+on|as\s+per|from|using|use|check|search|consult|refer\s+to|go\s+through|"
    rf"look\s+(?:in|at|through)|summari[sz]e|key\s+points\s+of)\s+{_MINE}{_DOC_NOUN}\b"
    # asking what they say: "what do my notes say", "does my report mention"
    rf"|\b{_MINE}{_DOC_NOUN}\s+(?:say|says|said|mention|mentions|state|states|describe|describes|cover|covers|"
    rf"explain|explains)\b"
    # "the regulation I uploaded", "from the paper we've uploaded"; "the uploaded paper"
    rf"|\b(?:the|from|in)\s+\w+(?:\s+\w+)?\s+(?:that\s+)?(?:i|we)(?:'ve|\s+have)?\s+uploaded\b"
    rf"|\bthe\s+uploaded\s+\w+",
    re.I)
# "without my notes", "don't use my documents", "not from my files": a request NOT to use them.
_DOC_REFUSAL = re.compile(r"\b(?:without|not|don'?t|do\s+not|never|instead\s+of|ignore|ignoring|outside(?:\s+of)?|"
                          r"rather\s+than|besides|apart\s+from)\b(?:\W+\w+){0,6}?\W+$", re.I)


# "what does the WHO document say about …", "how does the annual report describe …": asking what a specific
# document says. Only counted when the user has uploaded files (the router read it as "search the web" or "answer
# from memory" in testing); without uploads it is left to the router.
_DOC_SAYS = re.compile(
    r"\bthe\s+(?:[\w&.'-]+\s+){0,4}(?:document|report|paper|pdf|file|thesis|study|regulation|article|chapter|"
    r"section)\s+(?:say|says|said|mention|mentions|state|states|describe|describes|conclude|concludes|recommend|"
    r"recommends|cover|covers)\b",
    re.I)


# "how do I see the uploaded files on Google Drive?": a how-to question, not a request to read them
_HOW_TO = re.compile(r"^\W*how\s+(?:do|can|should|would|could)\s+(?:i|you|we|one)\b|^\W*how\s+to\b", re.I)
_DISTINCTIVE = re.compile(r"[\s._\-\d]")


def names_document(query: str, name: str) -> bool:
    """Does the message name this uploaded file? A distinctive name ("okapi_bm25.md", "Quarterly Report 2026") counts
    anywhere as a whole word or phrase. A one-word everyday name ("Budget") counts only when it is clearly the file:
    quoted, written with its capitals after the first word, or next to a document word ("the Budget file"), so "what
    is a budget deficit?" is not a question about the file."""
    name = name.strip()
    if len(name) <= 4:
        return False
    word = re.escape(name)
    if _DISTINCTIVE.search(name):
        return bool(re.search(rf"(?<!\w){word}(?!\w)", query, re.I))
    if re.search(rf"[\"'“‘]{word}[\"'”’]", query, re.I):
        return True
    if re.search(rf"\b{word}\s+{_DOC_NOUN}\b|\b{_DOC_NOUN}\s+(?:called|named)\s+{word}\b", query, re.I):
        return True
    return name[:1].isupper() and bool(re.search(rf"(?<=\S)\s+{word}\b", query))


def asks_for_documents(query: str, doc_names: list[str]) -> bool:
    """True when the message explicitly asks for the user's uploaded material or names an uploaded file."""
    how_to = bool(_HOW_TO.search(query))
    for m in _DOC_REQUEST.finditer(query):
        if not _DOC_REFUSAL.search(query[:m.start()]) and not (how_to and m.group(0).lower().startswith("the uploaded")):
            return True
    if doc_names and _DOC_SAYS.search(query) and not _DOC_REFUSAL.search(query[:_DOC_SAYS.search(query).start()]):
        return True
    for name in doc_names:
        if names_document(query, name):
            hit = re.search(re.escape(name.strip()), query, re.I)
            if not (hit and _DOC_REFUSAL.search(query[:hit.start()])):
                return True
    return False


_ABOUT_DOCUMENTS = re.compile(rf"\b(?:{_DOC_NOUN}|documents?)\b", re.I)

ROUTER_DOC_NAMES = 20  # file names listed in the router prompt; the rest are counted


def _doc_list(docs: list[str]) -> str:
    if not docs:
        return "(none uploaded)"
    more = len(docs) - ROUTER_DOC_NAMES
    return ", ".join(docs[:ROUTER_DOC_NAMES]) + (f" (and {more} more)" if more > 0 else "")


# Messages that are only a greeting, thanks or goodbye ("hi!", "thanks a lot", "good morning", "bye"). Anything
# more ("hi, what is X?") goes to the router.
_GREETING_WORD = (r"(?:hi+|hello|hey|hiya|howdy|greetings|good\s+(?:morning|afternoon|evening|night)|thanks|"
                  r"thank\s+(?:you|u)|thx|ty|cheers|bye|goodbye|bye\s+bye|see\s+(?:you|ya))")
_GREETING_FILLER = (r"(?:so\s+much|a\s+lot|very\s+much|again|there|everyone|all|for\s+the\s+help|"
                    r"for\s+your\s+help|later|soon)")
_PLAIN_SMALL_TALK = re.compile(
    rf"^{_GREETING_WORD}(?:[\s!.,:;~-]+(?:{_GREETING_WORD}|{_GREETING_FILLER}))*[\s!.,:;)(~-]*$", re.I)


def _code_route(state: AgentState) -> tuple | None:
    """Decisions plain enough to make without the router model (~1,000 tokens each):
    - a message that is only a greeting, thanks or goodbye -> small talk;
    - the first message of a conversation that explicitly asks for the uploaded documents -> documents
      (with no history the message is already standalone).
    Returns (kind, preference, clear, confidence_required, standalone, reason) or None."""
    query = state["query"].strip()
    managed = manage_in_code(state)
    if managed:
        return "document_action", "auto", True, False, query, managed
    if len(query) <= 40 and _PLAIN_SMALL_TALK.match(query):
        return "small_talk", "auto", True, False, query, "Plain greeting, thanks or goodbye (decided in code)."
    docs = state.get("doc_names", [])
    if docs and not state.get("history") and asks_for_documents(query, docs) and not _ACTION_WORD.search(query):
        return ("information_request", "documents", True, True, query,
                "First message, explicitly asks for the user's documents (decided in code).")
    return None


# A message naming a document that asks for a change goes to the router (it may be a document action), not
# straight to the documents in code.
_ACTION_WORD = re.compile(r"\b(?:re-?name|re-?title|retitle|replace|append|undo|edit|delete|remove|export|download|"
                          r"convert|fix|update|queue|cancel|change\s+the\s+(?:name|title))\b", re.I)
_BARE_UNDO = re.compile(r"^\s*(?:please\s+)?(?:undo|redo)(?:\s+(?:that|it|this|the\s+last(?:\s+(?:change|edit|rename))?))?"
                        r"(?:\s+please)?[\s.!]*$", re.I)
_QUEUE_STATUS = re.compile(r"^\s*(?:what'?s\s+(?:in\s+)?the\s+queue|queue\s+status|(?:how'?s|how\s+is)\s+the\s+"
                           r"(?:queue|batch)(?:\s+going)?|is\s+the\s+(?:batch|queue)\s+(?:done|finished))[\s?.!]*$", re.I)


# Right after the document agent changed a document, a message that carries on with that change goes back to it:
# "regenerate it again", "on second thought make it shorter", "a new version", "revert". Without this the router
# sent such follow-ups to model knowledge, which answered that it can't see or edit the file.
_FOLLOW_UP = re.compile(   # clear follow-up wording only: anything looser is left to the router (see _recent_change)
    r"\b(?:re-?generate|re-?do|re-?write|re-?word|re-?phrase|(?:it|that|this|one)\s+again|try\s+again|"
    r"second\s+thoughts?|revert|go\s+back|put\s+(?:it|that)\s+back|undo\s+(?:it|that)|"
    r"(?:make|change|shorten|lengthen|condense|expand)\s+(?:it|that|this)|"
    r"another\s+(?:version|draft|try|go)|new\s+(?:version|wording|draft)|different\s+(?:wording|version)|"
    r"generate\s+(?:it|that|this|another))\b", re.I)
FOLLOW_UP_MAX_WORDS = 30
_UNDO_WORDS = ("undo", "revert")


def _near(word: str, target: str) -> bool:
    """One letter wrong, missing, extra, or two neighbours swapped ("udno", "undoo", "revrt")."""
    if word == target:
        return True
    if abs(len(word) - len(target)) > 1:
        return False
    if len(word) == len(target):
        diff = [i for i, (a, b) in enumerate(zip(word, target)) if a != b]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                   and word[diff[0]] == target[diff[1]] and word[diff[1]] == target[diff[0]])
    short, long_ = sorted((word, target), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _undo_typo(query: str) -> bool:
    """A bare undo, spelled wrong: one word near "undo" or "revert", with "please", "it" or "that" around it."""
    words = [w for w in re.findall(r"[a-z]+", query.lower()) if w not in ("please", "it", "that", "this", "pls")]
    return len(words) == 1 and any(_near(words[0], t) for t in _UNDO_WORDS)


def _recent_change(state: AgentState) -> str:
    changed = state.get("agent_changed") or []
    if not changed:
        return ""
    return (f"The previous answer {'; '.join(changed)}. A message that continues that work (rewriting, regenerating, "
            "expanding, shortening or undoing it, or a new version of the same passage) is a document_action.\n\n")


# The library's own state (rename and edit history, the list of documents): only the agent knows it.
_LIBRARY_STATE = re.compile(r"^\s*(?:(?:which|what)\s+(?:of\s+)?(?:my\s+)?(?:documents|docs|files)\s+"
                            r"(?:have\s+been|were|got|did\s+you)\s+(?:renamed|retitled|edited|changed)|"
                            r"(?:list|show)\s+(?:me\s+)?(?:all\s+)?my\s+(?:documents|docs|files))[\s?.!]*$", re.I)


def manage_in_code(state: AgentState) -> str | None:
    """The few messages that go to the document agent without the router, with the reason; None otherwise.
    Kept narrow on purpose: "rename" alone is not one ("how do I rename a file in Linux?" is a question)."""
    query = state["query"]
    if state.get("agent_pending"):
        return "The document agent asked a question last turn; this is the answer (decided in code)."
    if _BARE_UNDO.match(query):
        return "A bare undo (decided in code)."
    if state.get("agent_changed"):
        if _undo_typo(query):
            return "An undo, misspelled, right after a change (decided in code)."
        if len(query.split()) <= FOLLOW_UP_MAX_WORDS and _FOLLOW_UP.search(query):
            return "Continues the change the document agent just made (decided in code)."
    if _QUEUE_STATUS.match(query):
        return "Asks about the queued document tasks (decided in code)."
    if _LIBRARY_STATE.match(query):
        return "Asks about the library itself: its documents or their rename and edit history (decided in code)."
    return None


def _document_reference(state: AgentState) -> dict | None:
    """The route for a message that points at a document ("the document I just uploaded", "my latest upload", a
    title or file name): the documents, found by id, without the relevance gate (see graph/doc_reference.py)."""
    query = state["query"].strip()
    if not state.get("user_id") or manage_in_code(state) or _ACTION_WORD.search(query):
        return None
    found = doc_reference.resolve(query, state["user_id"], state.get("conversation_id"))
    if not found:
        return None
    docs, why = found
    update = _route_update(state, "information_request", "documents", True, True, query,
                           f"The message points at a document: {why} (decided in code).", [], decided_in_code=True)
    update["intent"] = "rag"
    update["doc_ref_ids"] = [d["id"] for d in docs]
    update["doc_ref_titles"] = [d["title"] for d in docs]
    return update


def router_node(state: AgentState) -> dict:
    docs = state.get("doc_names", [])
    # Safety net (graph/sensitivity.py): plain emergencies and self-harm wording are decided in code, no model.
    emergency = sensitivity.emergency_match(state["query"])
    if emergency:
        log.info("Emergency wording (%s) in the message: care first, decided in code", emergency)
        return _route_update(state, "small_talk", "auto", True, False, state["query"],
                             f"Emergency or self-harm wording ({emergency}), decided in code.", [],
                             decided_in_code=True, care_first=True, care_reason="emergency_regex",
                             care_severity=emergency)
    ref = _document_reference(state)
    if ref:
        return ref
    shortcut = _code_route(state)
    if shortcut:
        return _route_update(state, *shortcut, review_steps=[], decided_in_code=True)

    # A possible disclosure: the Qwen classifier runs next to the router call, so it adds no latency.
    classifier = sensitivity.start(state["query"], state.get("history", []))

    memory_text = memory_lines(memories_for_decision(state.get("memories", []), state["query"]))

    prompt = ROUTER_PROMPT.format(
        today=today(),
        doc_count=len(docs),
        doc_names=_doc_list(docs),
        memories=memory_text,
        history=history_to_text(state.get("history", [])[-6:]),
        query=state["query"],
        recent_change=_recent_change(state),
    )

    review_context = (
        "Review the intake classification. Correct genuine errors without "
        "replacing valid decisions with a generic default.\n"
        "Use model_knowledge for ordinary self-contained questions, documents "
        "when the user wants their uploaded material, and web for current or "
        "explicitly online information. Preserve conversational context. "
        "care_first must be true when the user disclosed something distressing (death, serious illness, self-harm, abuse, crisis) and the reply should be about the person, or is their first insistence on an unrelated request after that: "
        "do not clear it because the message also contains an ordinary request.\n\n"
        f"Documents: {', '.join(docs[:20]) or '(none)'}\n"
        f"Memories:\n{memory_text}\n"
        f"Recent conversation:\n"
        f"{history_to_text(state.get('history', [])[-2:], max_chars=200)}\n"
        f"Latest message: {state['query']}"
    )

    review_steps: list[dict] = []

    try:
        r, review_steps = verified_decision(
            prompt,
            Route,
            "intake decision",
            review_context=review_context,
        )

        kind = "document_action" if r.document_action else r.message_type
        pref = r.source_preference
        clear = r.query_is_clear
        confidence_required = r.confidence_required
        standalone = r.standalone_query.strip()
        reason = r.reasoning
        care_first = r.care_first

    except Exception as exc:
        log.warning("Router failed; using safe defaults: %s", exc)

        kind = "information_request"
        pref = "auto"
        clear = True
        standalone = state["query"]
        reason = "Router error; using the default source order."
        confidence_required = True
        care_first = False

    care_first, care_reason, care_severity = sensitivity.combine(
        None, sensitivity.collect(classifier), care_first,
        confirmation=sensitivity.confirmed(state["query"], state.get("history", [])))
    return _route_update(state, kind, pref, clear, confidence_required, standalone, reason, review_steps,
                         care_first=care_first, care_reason=care_reason, care_severity=care_severity)


def _route_update(state: AgentState, kind: str, pref: str, clear: bool, confidence_required: bool,
                  standalone: str, reason: str, review_steps: list[dict], decided_in_code: bool = False,
                  care_first: bool = False, care_reason: str = "", care_severity: str = "") -> dict:
    docs = state.get("doc_names", [])
    standalone = standalone or state["query"]
    notices: list[str] = []

    if kind == "small_talk" and docs and _ABOUT_DOCUMENTS.search(state["query"]) and not _PLAIN_SMALL_TALK.match(
            state["query"].strip()):
        log.info("Router called a message about the user's documents small talk; answering it from them")
        reason = f"A message about the user's documents is not small talk. {reason}"
        kind, pref = "information_request", "documents"

    if kind == "information_request" and pref != "documents" and asks_for_documents(state["query"], docs):
        log.info("Router chose %s, but the message explicitly asks for the user's documents", pref)
        reason = f"The message explicitly asks for the user's documents (router had chosen {pref}). {reason}"
        pref = "documents"

    if care_first:
        # A distress message: the reply is about the person. The small-talk path writes it (no search, no
        # retrieval, no answer check that could call a deliberate deferral "not an answer"), under SENSITIVE_RULES.
        intent = "greeting"
        detail = (f"The user needs care before the task: replying to the person, no search "
                  f"(triggered by {care_reason}). {reason}")

    elif kind == "document_action":
        intent = "manage"
        detail = f"A change to the user's documents: the document agent handles it. {reason}"

    elif kind == "small_talk":
        intent = "greeting"
        detail = f"Small talk. {reason}"

    elif pref == "documents" and docs:
        intent = "rag"
        detail = f"User requested uploaded documents. {reason}"

    elif pref == "documents":
        intent = "direct"
        notices.append(NO_DOCS_NOTICE)
        detail = (
            "No uploaded documents are available; trying model knowledge "
            f"with an explicit limitation. {reason}"
        )

    elif pref == "model_knowledge":
        intent = "direct"
        detail = f"Answering from model knowledge. {reason}"

    elif pref == "web":
        intent = "web_search"
        detail = f"Using web search. {reason}"

    else:
        # Auto deliberately starts with model knowledge, NOT documents. Starting with documents whenever
        # any were uploaded sent casual and philosophical questions into the RAG pipeline. Questions that
        # really need the documents are still caught: the knowledge gate refuses anything that refers to
        # the user's own material, and the fallback then tries the documents next.
        intent = "direct"
        detail = f"Using model knowledge first in auto mode. {reason}"

    if intent in ("rag", "web_search") and not clear:
        detail += " The query is unclear and should be rewritten before searching."

    log.info(
        "Router decision: intent=%s preference=%s clear=%s query=%r reason=%s",
        intent,
        pref,
        clear,
        standalone,
        reason,
    )

    return {
        "intent": intent,
        "source_preference": pref,
        "query_is_clear": clear,
        "confidence_required": confidence_required,
        "standalone_query": standalone,
        "route_reason": reason,
        "care_first_reason": care_reason if care_first else "",
        "care_severity": care_severity if care_first else "",
        "search_queries": [standalone],
        "attempts": 0,
        "tried_sources": [],
        "notices": notices,
        "rewrite_reason": "" if clear else "vague_query",
        "trace": [
            _step(
                "router",
                detail,
                intent=intent,
                source_preference=pref,
                query_is_clear=clear,
                standalone_query=standalone,
                decided_in_code=decided_in_code,
                **({"care_first_reason": care_reason, "care_severity": care_severity} if care_first else {}),
            ),
            *review_steps,
        ],
    }


# ============================================================
# 1b. Document actions (the library's agent)
# ============================================================

def manage_node(state: AgentState) -> dict:
    """Rename, edit, undo, queue or export through the library's agent (backend/library/agent.py), in this
    conversation's agent session. Each tool call is shown as it happens. No answer check: the agent's replies
    about its own actions are written from what the tools did."""
    from backend.evaluation.reviewer import emit_live
    from backend.library import agent

    steps: list[dict] = []

    def on_step(name: str, args: dict, result: dict) -> None:
        step = _step("manage", f"{name}: {result.get('status', 'done')}", tool=name, args=args,
                     status=result.get("status"))
        steps.append(step)
        emit_live(step)

    try:
        if state.get("agent_changed") and _undo_typo(state["query"]) and not _BARE_UNDO.match(state["query"]):
            titles = re.findall(r'"([^"]+)"', state["agent_changed"][-1])
            out = agent.confirm_undo(state["conversation_id"], state["query"], titles[0] if titles else None,
                                     owner=state["user_id"])
        else:
            out = agent.chat(state["conversation_id"], state["query"], owner=state["user_id"], on_step=on_step,
                             context_doc_ids=state.get("cited_doc_ids") or [],
                             other_answer=state.get("other_answer"))
    except PermissionError:
        out = {"reply": "That chat belongs to another user.", "actions": [], "failed": True}
    return {
        "answer": out["reply"],
        "tool": "manage_documents",
        "actions": out.get("actions", []),
        "sources": [],
        "evaluation": None,
        "trace": [*steps, _step("manage", f"{len(out.get('actions', []))} change(s) made.",
                                failed=out.get("failed", False))],
    }


# ============================================================
# 2. Greeting
# ============================================================

def greeting_node(state: AgentState) -> dict:
    def write():
        return greeting.respond(
            state["query"],
            state.get("history", []),
            state.get("username", "there"),
            len(state.get("doc_names", [])),
            state.get("memories", []),
            severity=state.get("care_severity", ""),
        )

    text, _ = guards.guarded(write(), write)

    return {
        "answer": text,
        "tool": "greeting",
        "sources": [],
        "evaluation": None,
        "notices": _notices_after_writing(state),
        "trace": [
            _step("greeting", "Responded conversationally.")
        ],
    }


# ============================================================
# 3. Model knowledge
# ============================================================

def direct_node(state: AgentState) -> dict:
    text, needs_web, gate = direct_answer.answer(
        state["standalone_query"],
        state.get("history", []),
        state.get("confidence_required", True),
        state.get("memories", []),
    )

    if text and not needs_web:
        text, _ = guards.guarded(text, lambda: direct_answer.answer(
            state["standalone_query"], state.get("history", []), state.get("confidence_required", True),
            state.get("memories", []))[0])

    tried = _with(state.get("tried_sources"), "direct")
    notices = _notices_after_writing(state)

    gate_data = (
        {
            "confidence": gate.confidence,
            "time_sensitive": gate.time_sensitive,
            "references_user_material": gate.references_user_material,
            "gate_reason": gate.reason,
        }
        if gate
        else {"gate": "skipped"}
    )

    if needs_web:
        return {
            "answer": "",
            "tool": None,
            "sources": [],
            "evaluation": None,
            "tried_sources": tried,
            "notices": notices,
            "trace": [
                _step(
                    "direct_answer",
                    "The confidence gate rejected a direct answer.",
                    **gate_data,
                )
            ],
        }

    return {
        "answer": text,
        "tool": "direct",
        "sources": [],
        "evaluation": None,
        "tried_sources": tried,
        "notices": notices,
        "trace": [
            _step(
                "direct_answer",
                "Answered from model knowledge.",
                **gate_data,
            )
        ],
    }


# ============================================================
# 4. Query rewriting
# ============================================================

class Rewrite(BaseModel):
    rewritten_query: str = Field(
        description="A clearer, more specific search query."
    )
    expansions: list[str] = Field(
        description=(
            "Up to three meaningfully different alternative queries, using "
            "different vocabulary or broader search phrasing."
        )
    )
    strategy: str = Field(
        description="One short sentence describing the rewrite."
    )
    confidence: Literal["high", "medium", "low"] = Field(
        description="Confidence that the rewritten query will help."
    )


REWRITE_PROMPT = """Improve a search query for {target}.
Today is {today}.

Original user question: {query}
Self-contained version: {standalone}
Recent conversation:
{history}
{docs_line}

Why rewriting is needed: {reason}
{feedback}

Queries already tried; do not repeat them:
{tried}

Attempt number: {attempt}

Attempt 1: resolve ambiguity, fix wording, and use precise terminology.
Later attempts: broaden the search, use different vocabulary, or split the
question into useful sub-questions.

Preserve the user's intent. Never invent facts or insert an expected answer.
{extra}
"""


_REASONS = {
    "vague_query": (
        "The query is vague or ambiguous and would retrieve poorly as written."
    ),
    "no_relevant_docs": (
        "The previous document search returned no relevant passages."
    ),
    "insufficient_answer": (
        "The evaluator judged the previous answer insufficient."
    ),
    "no_web_results": (
        "The web search returned no usable results."
    ),
    "weak_match": (
        "The documents contain related material but no clear answer."
    ),
}


def rewrite_node(state: AgentState) -> dict:
    is_web = state["intent"] == "web_search"

    standalone = _normalize_query(state["standalone_query"])
    previous_rewrites = state.get("rewritten_queries", [])

    tried = list(
        dict.fromkeys(
            q for q in [standalone, *previous_rewrites]
            if _normalize_query(q)
        )
    )

    reason_key = state.get("rewrite_reason") or "vague_query"
    missing = (state.get("evaluation") or {}).get("missing", "")

    prompt = REWRITE_PROMPT.format(
        target=(
            "a web search engine"
            if is_web
            else "semantic search over the user's documents"
        ),
        today=today(),
        query=state["query"],
        standalone=standalone,
        history=history_to_text(state.get("history", [])[-4:]),
        docs_line=(
            ""
            if is_web
            else f"User documents: {', '.join(state.get('doc_names', [])[:30])}"
        ),
        reason=_REASONS.get(reason_key, reason_key),
        feedback=(
            f"Evaluator feedback on missing information: {missing}"
            if missing
            else ""
        ),
        tried="; ".join(tried),
        attempt=max(1, state.get("attempts", 0) + 1),
        extra=(
            "Use concise search-engine keywords and preserve explicit dates."
            if is_web
            else "Phrase queries as statements that could appear in the documents."
        ),
    )

    review_context = (
        "Rewrite a search query while preserving the user's intent. "
        "Do not invent facts, include the expected answer, or repeat tried "
        "queries. Alternatives should use different vocabulary.\n\n"
        f"Original question: {state['query']}\n"
        f"Self-contained version: {standalone}\n"
        f"Reason: {_REASONS.get(reason_key, reason_key)}\n"
        f"Already tried: {'; '.join(tried)}\n"
        f"Evaluator feedback: {missing}"
    )

    review_steps: list[dict] = []

    try:
        r, review_steps = verified_decision(
            prompt,
            Rewrite,
            "query rewrite",
            review_context=review_context,
        )

        rewritten = _normalize_query(r.rewritten_query) or standalone
        expansions = [
            _normalize_query(q)
            for q in r.expansions
            if _normalize_query(q)
        ]
        strategy = r.strategy

    except Exception as exc:
        log.warning("Rewrite failed: %s", exc)
        rewritten = standalone
        expansions = []
        strategy = "Rewrite failed; retained the original query."

    # Web search uses at most two queries per round. RAG can use more.
    candidates = (
        [rewritten, *expansions[:1]]
        if is_web
        else [rewritten, *expansions[:3]]
    )

    # Deduplicate the candidates themselves.
    unique_candidates = list(
        dict.fromkeys(q for q in candidates if _normalize_query(q))
    )

    # Do not silently send duplicates when genuinely new queries exist.
    tried_keys = {_query_key(q) for q in tried}
    new_queries = [
        q for q in unique_candidates
        if _query_key(q) not in tried_keys
    ]

    if new_queries:
        search_queries = new_queries
    else:
        # Keep the graph's search input valid. The workflow must enforce the
        # attempt budget so repeated fallback queries cannot loop forever.
        search_queries = [standalone]
        strategy += " No new query was produced."

    return {
        "search_queries": search_queries,
        # AgentState uses operator.add for this field, so this appends the
        # rewrite to the accumulated history rather than replacing it.
        "rewritten_queries": [rewritten],
        "trace": [
            _step(
                "rewrite_query",
                f"{'Expanded' if expansions else 'Rewrote'} query "
                f"({reason_key.replace('_', ' ')}): {strategy}",
                rewritten=rewritten,
                expansions=expansions,
                search_queries=search_queries,
            ),
            *review_steps,
        ],
    }


# ============================================================
# 5. RAG: retrieve -> grade -> generate
# ============================================================

def _retrieve_referenced(state: AgentState) -> dict:
    """Read the documents the message points at, by id, with no relevance threshold: "the document I just
    uploaded" shares no words with its passages, so the gate would reject exactly the right document."""
    ids = state["doc_ref_ids"]
    titles = state.get("doc_ref_titles") or []
    query = state.get("standalone_query") or state["query"]
    attempt = state.get("attempts", 0) + 1
    per_doc = max(2, settings.retrieval_k // len(ids)) if len(ids) > 1 else settings.retrieval_k + 2
    hits: list[dict] = []
    failure = None
    for i, doc_id in enumerate(ids):
        queries = [query] + ([titles[i]] if i < len(titles) and titles[i] else [])
        for wait in (0, 2):
            if wait:
                time.sleep(wait)
            try:
                found = doc_rag.search(queries, state["user_id"], k=per_doc, min_score=0.0, doc_id=doc_id)
                hits.extend(found["passages"])
                failure = None
                break
            except Exception as exc:
                failure = exc
                log.warning("Document search failed%s: %s", ", retrying" if not wait else "", exc)
        if failure:
            break
    if failure and not hits:
        return {
            "documents": [], "attempts": attempt, "docs_off_topic": True, "docs_search_failed": True,
            "tried_sources": _with(state.get("tried_sources"), "rag"),
            "trace": [_step("retrieve", "The referenced document could not be searched because the search service "
                                        "was unavailable.", error=str(failure)[:200])],
        }
    return {
        "documents": hits, "attempts": attempt, "docs_off_topic": not hits, "docs_search_failed": False,
        "tried_sources": _with(state.get("tried_sources"), "rag"),
        "trace": [_step("retrieve", f"Read the document the message points at ({', '.join(titles) or ', '.join(ids)}): "
                                    f"{len(hits)} passage(s), relevance gate skipped.",
                        doc_ids=ids, candidates=len(hits))],
    }


def retrieve_node(state: AgentState) -> dict:
    if state.get("doc_ref_ids"):
        return _retrieve_referenced(state)

    queries = state.get("search_queries") or [
        state["standalone_query"]
    ]
    attempt = state.get("attempts", 0) + 1
    use_rerank = doc_rag.available()

    k = settings.rerank_candidates - 2 if use_rerank else None

    hits, failure = None, None

    for wait in (0, 2):
        if wait:
            time.sleep(wait)

        try:
            found = doc_rag.search(
                queries,
                state["user_id"],
                k=k,
                min_score=0.0 if use_rerank else None,
                rerank_query=state["standalone_query"] if use_rerank else None,
                mmr=True,
            )
            hits = found["passages"]
            break
        except Exception as exc:
            failure = exc
            log.warning(
                "Document search failed%s: %s",
                ", retrying" if not wait else "",
                exc,
            )

    if hits is None:
        return {
            "documents": [],
            "attempts": attempt,
            "docs_off_topic": True,
            "docs_search_failed": True,
            "tried_sources": _with(state.get("tried_sources"), "rag"),
            "trace": [
                _step(
                    "retrieve",
                    "Your documents could not be searched because the "
                    "search service was unavailable.",
                    error=str(failure)[:200],
                )
            ],
        }

    top = max((h.get("score", 0.0) for h in hits), default=None)
    keyword_only = bool(hits) and all(
        h.get("dense_rank") is None for h in hits
    )

    mode = (
        "keyword search only (meaning search unavailable)"
        if keyword_only
        else f"{settings.retrieval_mode} search"
    )

    detail = (
        f"Attempt {attempt}: {mode}; {len(queries)} quer"
        f"{'y' if len(queries) == 1 else 'ies'}, "
        f"{len(hits)} candidate chunk(s)"
    )

    if use_rerank:
        return {
            "documents": hits,
            "attempts": attempt,
            "docs_off_topic": not hits,
            "docs_search_failed": False,
            "tried_sources": _with(state.get("tried_sources"), "rag"),
            "trace": [
                _step(
                    "retrieve",
                    detail + ("." if hits else "; no candidates found."),
                    queries=queries,
                    candidates=len(hits),
                    top_score=top,
                    keyword_only=keyword_only,
                )
            ],
        }

    off_topic = (
        keyword_only
        or top is None
        or top < settings.rag_skip_score
    )

    if off_topic:
        detail += (
            f"; best match {top:.2f} is below "
            f"{settings.rag_skip_score:.2f}."
            if top is not None
            else "; no useful candidates found."
        )
    else:
        detail += f" (best match {top:.2f})."

    return {
        "documents": hits,
        "attempts": attempt,
        "docs_off_topic": off_topic,
        "docs_search_failed": False,
        "tried_sources": _with(state.get("tried_sources"), "rag"),
        "trace": [
            _step(
                "retrieve",
                detail,
                queries=queries,
                candidates=len(hits),
                top_score=top,
                keyword_only=keyword_only,
            )
        ],
    }


_ZONE_TEXT = {
    "high": "strong match",
    "mid": "partial match",
    "low": "no real match",
}


def _zone(best_relevance: float | None) -> str:
    """The confidence zone of the best rerank score (thresholds calibrated on the benchmark; the service uses the same)."""
    high, low = settings.voyage_relevance_high, settings.voyage_relevance_low
    if best_relevance is None or best_relevance < low:
        return "low"
    return "high" if best_relevance >= high else "mid"


def grade_node(state: AgentState) -> dict:
    candidates = state.get("documents", [])
    if state.get("doc_ref_ids") and candidates:   # the user named the document: every passage of it is evidence
        return {
            "documents": candidates,
            "match_zone": "high",
            "trace": [_step("grade_documents", f"The message points at a specific document: its {len(candidates)} "
                                               "passage(s) are used without a relevance check.")],
        }
    # The Document service already reranked the candidates (and chose the diverse passages with MMR) when it could;
    # candidates without a "relevance" mean it could not score, and the LLM checks them below.
    ranked = (
        candidates
        if candidates and all("relevance" in h for h in candidates)
        else None
    )

    if ranked is not None:
        if not ranked:
            return {
                "documents": [],
                "match_zone": "low",
                "rewrite_reason": "no_relevant_docs",
                "trace": [
                    _step(
                        "grade_documents",
                        "The reranker returned no usable passages.",
                    )
                ],
            }

        best = ranked[0]["relevance"]
        scorer = ranked[0].get("scorer")
        zone = _zone(best)
        chosen = sorted((h for h in ranked if h.get("selected")), key=lambda h: h["selected"]) if zone != "low" else []

        detail = (
            f"Reranked {len(ranked)} candidates with Voyage: "
            f"best relevance {best:.2f} -> {_ZONE_TEXT[zone]}"
        )

        if chosen:
            detail += f"; selected {len(chosen)} diverse passages using MMR."
        else:
            detail += " No passages selected."

        update = {
            "documents": chosen if zone == "high" else [],
            "match_zone": zone,
            "trace": [
                _step(
                    "grade_documents",
                    detail,
                    best_relevance=best,
                    zone=zone,
                    scorer=scorer,
                    relevances=[
                        h["relevance"] for h in ranked[:8]
                    ],
                )
            ],
        }

        if zone == "mid":
            update["rewrite_reason"] = "weak_match"
        elif zone == "low":
            update["rewrite_reason"] = "no_relevant_docs"

        return update

    # No reranker could score (disabled, or Voyage failed with no local backup): the LLM checks the
    # passages instead. The search fetched extra candidates for the reranker; the LLM gets the top few.
    if doc_rag.available():
        candidates = candidates[: settings.retrieval_k + 2]

    relevant, review_steps = grade_documents(
        state["standalone_query"],
        candidates,
    )

    update = {
        "documents": relevant,
        "match_zone": "",
        "trace": [
            _step(
                "grade_documents",
                f"{len(relevant)}/{len(candidates)} chunks judged relevant.",
                relevant=len(relevant),
                candidates=len(candidates),
            ),
            *review_steps,
        ],
    }

    if not relevant:
        update["rewrite_reason"] = "no_relevant_docs"

    return update


def generate_rag_node(state: AgentState) -> dict:
    docs = state.get("documents", [])

    text = rag.generate(
        state["standalone_query"],
        docs,
        state.get("history", []),
    )

    notices = _notices_after_writing(state)

    if text:
        text, _ = guards.guarded(text, lambda: rag.generate(state["standalone_query"], docs, state.get("history", [])))

    if not text:
        return {
            "answer": "",
            "tool": None,
            "sources": [],
            "evaluation": None,
            "documents": [],
            "rewrite_reason": "no_relevant_docs",
            "notices": notices,
            "trace": [
                _step(
                    "generate",
                    f"The {len(docs)} selected chunks did not answer the question.",
                )
            ],
        }

    return {
        "answer": text,
        "tool": "rag",
        "sources": rag.to_sources(docs),
        "notices": notices,
        "trace": [
            _step(
                "generate",
                f"Generated an answer from {len(docs)} document chunks.",
            )
        ],
    }


# ============================================================
# 6. Web search -> generate
# ============================================================

def web_search_node(state: AgentState) -> dict:
    """Search using distinct queries and replace the current result set."""
    raw_queries = state.get("search_queries") or [
        state["standalone_query"]
    ]

    queries = list(
        dict.fromkeys(
            _normalize_query(q)
            for q in raw_queries
            if _normalize_query(q)
        )
    )[:2]

    results: list[dict] = []
    seen_urls: set[str] = set()
    failures: list[str] = []

    for query in queries:
        try:
            query_results = web_search.search(query) or []
        except Exception as exc:
            log.warning("Web search failed for %r: %s", query, exc)
            failures.append(str(exc)[:200])
            continue

        for result in query_results:
            if not isinstance(result, dict):
                continue

            url = result.get("url")
            content = result.get("content")

            if not url or not content:
                continue

            normalized_url = url.strip().rstrip("/").casefold()

            if normalized_url in seen_urls:
                continue

            seen_urls.add(normalized_url)
            results.append(result)

    results = results[: settings.web_results + 2]
    attempt = state.get("attempts", 0) + 1

    update = {
        # Replace old results even when the new search returns nothing.
        "web_results": results,
        "attempts": attempt,
        "tried_sources": _with(
            state.get("tried_sources"),
            "web_search",
        ),
        # Do not retain an old answer as the output of a failed search.
        "answer": "",
        "tool": None,
        "sources": [],
        "evaluation": None,
        "trace": [
            _step(
                "web_search",
                f"Attempt {attempt}: found {len(results)} usable web result(s).",
                queries=queries,
                urls=[r["url"] for r in results],
                failures=failures,
            )
        ],
    }

    if not results:
        update["rewrite_reason"] = "no_web_results"

    return update


def generate_web_node(state: AgentState) -> dict:
    """Generate only when the current search has returned results."""
    results = state.get("web_results", [])

    if not results:
        return {
            "answer": "",
            "tool": None,
            "sources": [],
            "evaluation": None,
            "rewrite_reason": "no_web_results",
            "trace": [
                _step(
                    "generate",
                    "Skipped web-answer generation because no results were available.",
                )
            ],
        }

    text = web_search.generate(
        state["standalone_query"],
        results,
        state.get("history", []),
    )

    if text:
        text, _ = guards.guarded(text, lambda: web_search.generate(
            state["standalone_query"], results, state.get("history", [])))

    if not text:
        return {
            "answer": "",
            "tool": None,
            "sources": [],
            "evaluation": None,
            "rewrite_reason": "insufficient_answer",
            "trace": [
                _step(
                    "generate",
                    "Web sources did not produce an answer.",
                )
            ],
        }

    return {
        "answer": text,
        "tool": "web_search",
        "sources": web_search.to_sources(results),
        "notices": _notices_after_writing(state),
        "trace": [
            _step(
                "generate",
                f"Generated a candidate answer from {len(results)} web source(s).",
            )
        ],
    }


# ============================================================
# 7. Evaluation
# ============================================================

_CITATION = re.compile(r"\[(\d{1,2}(?:\s*,\s*\d{1,2})*)\]")


def _cited(items: list, answer: str) -> list[tuple[int, dict]]:
    """The evidence items the answer cites, with their [n] numbers. The checker only needs these: a claim can
    only be supported by the passage it cites, and leaving out the rest saves ~500-800 tokens per check.
    If the answer cites nothing usable, every item is sent."""
    numbered = list(enumerate(items, start=1))
    cited = {int(n) for group in _CITATION.findall(answer or "") for n in group.split(",")}
    return [(i, item) for i, item in numbered if i in cited] or numbered


def _code_check(state: AgentState) -> dict | None:
    """The answer check without a model, for document answers on strong evidence and for web answers. Returns a
    passing evaluation if the citations hold up, or None when the large model should check the answer (code
    flagged something, the evidence was weak, a web answer says the results miss part of the question, or this
    isn't a document or web answer)."""
    tool = state.get("tool")
    if not settings.citation_precheck:
        return None
    if tool == "rag" and state.get("match_zone") == "high":
        evidence = [d.get("content", "") for d in state.get("documents", [])]
    elif tool == "web_search":
        evidence = [r.get("content", "") for r in state.get("web_results", [])]
    else:
        return None
    report = citations.check(state.get("answer", ""), evidence, question=state.get("standalone_query", ""))
    if not report.ok:
        log.info("Code citation check flagged the answer (%s); asking the model", "; ".join(report.problems))
        return None
    # Whether a partial answer is enough is the model's call (it may send the question to another source).
    if tool == "web_search" and report.gaps:
        log.info("Web answer says the results miss part of the question; asking the model")
        return None
    return {"sufficient": True, "grounded": True, "score": 4, "missing": "", "checked_by": "code",
            "citation_support": report.support}


def evaluate_node(state: AgentState) -> dict:
    tool = state.get("tool")
    answer_text = state.get("answer", "")

    if tool == "rag":
        context = "\n\n".join(
            rag.format_block(i, d)
            for i, d in _cited(state.get("documents", []), answer_text)
        )
    elif tool == "web_search":
        context = "\n\n".join(
            f"[{i}] {r.get('content', '')[:1200]}"
            for i, r in _cited(state.get("web_results", []), answer_text)
        )
    else:
        context = None

    notices = list(state.get("notices", []))

    try:
        ev = _code_check(state) or evaluate_answer(
            state["standalone_query"],
            state["answer"],
            context,
        )
    except Exception as exc:
        # Neither model could check the answer (usually both are rate-limited). Rejecting it would
        # throw away an answer that was written from real sources and leave the user with nothing;
        # passing it silently would claim a check that never happened. So: keep it, at the lowest
        # score (any checked candidate beats it), and tell the user it is unchecked.
        log.warning("Answer evaluation failed, returning the answer as unverified: %s", exc)

        ev = {
            "sufficient": True,
            "grounded": True,
            "score": 1,
            "missing": "",
            "verified": False,
            "error": str(exc)[:200],
        }
        if UNVERIFIED_NOTICE not in notices:
            notices.append(UNVERIFIED_NOTICE)

    candidate = {
        "answer": state.get("answer", ""),
        "tool": tool,
        "sources": state.get("sources", []),
        "evaluation": ev,
        "notices": notices,
    }

    best = state.get("best")

    # Never store an answer known to be ungrounded as the best source-based
    # fallback. A direct answer has no retrieved context, so its evaluator
    # result must be interpreted according to the evaluator's own semantics.
    if ev.get("grounded", True):
        old_score = (
            (best or {}).get("evaluation", {}).get("score", 0)
        )
        new_score = ev.get("score", 0)

        if best is None or new_score > old_score:
            best = candidate

    ok = bool(
        ev.get("sufficient")
        and ev.get("grounded", True)
    )

    detail = (
        f"Answer {'sufficient' if ok else 'NOT sufficient'} "
        f"(score {ev.get('score')}/5, "
        f"grounded={ev.get('grounded')})."
    )
    if ev.get("checked_by") == "code":
        detail = (f"Citations checked in code: every claim is cited and found in its passage "
                  f"(support {ev['citation_support']:.2f}); model check skipped.")

    if not ok and ev.get("missing"):
        detail += f" Missing: {ev['missing']}"

    update = {
        "evaluation": ev,
        "best": best,
        "notices": notices,
        "trace": [
            _step(
                "evaluate",
                detail,
                **ev,
            )
        ],
    }

    if not ok:
        update["rewrite_reason"] = "insufficient_answer"

    return update


# ============================================================
# 8. Fallback
# ============================================================

def fallback_node(state: AgentState) -> dict:
    """Move to the next untried source in the order the user's preference implies (the graph's only
    fallback; workflow.py used to carry a second copy with a different order)."""
    current = state.get("intent")
    nxt = next_source(state)

    if nxt is None:
        return {
            "intent": "exhausted",
            "trace": [
                _step(
                    "fallback",
                    "All eligible sources have been tried.",
                    tried_sources=state.get("tried_sources", []),
                )
            ],
        }

    notice = FALLBACK_NOTICES.get((current, nxt))

    if current == "rag" and state.get("docs_search_failed"):
        notice = (
            "Your documents could not be searched because the search service "
            "was unavailable, so this answer comes from "
            f"{SOURCE_NAMES[nxt]}."
        )

    notices = list(state.get("notices", []))

    if notice and notice not in notices:
        notices.append(notice)

    return {
        "intent": nxt,
        "attempts": 0,
        "search_queries": [state.get("standalone_query") or state["query"]],
        "rewrite_reason": "",
        "answer": "",
        "tool": None,
        "sources": [],
        "evaluation": None,
        "documents": [],
        "web_results": [],
        "docs_off_topic": False,
        "docs_search_failed": False,
        "match_zone": "",
        "notices": notices,
        "trace": [
            _step(
                "fallback",
                f"Nothing usable from {SOURCE_NAMES.get(current, current)}; "
                f"trying {SOURCE_NAMES[nxt]}.",
                source=nxt,
            )
        ],
    }


# ============================================================
# 9. Terminal nodes
# ============================================================

def no_results_node(state: AgentState) -> dict:
    tried = [
        SOURCE_NAMES[source]
        for source in state.get("tried_sources", [])
        if source in SOURCE_NAMES
    ]

    if len(tried) > 1:
        where = ", ".join(tried[:-1]) + f" or {tried[-1]}"
    elif tried:
        where = tried[0]
    else:
        where = "any source"

    text = (
        f"I couldn't find a reliable answer to this in {where}. "
        "Try rephrasing with more specific details, such as names, dates, "
        "or places, or upload a document that covers this topic."
    )

    return {
        "answer": text,
        "tool": "no_results",
        "sources": [],
        "evaluation": None,
        "notices": [],
        "trace": [
            _step(
                "no_results",
                "No source produced a usable answer.",
            )
        ],
    }


def finalize_node(state: AgentState) -> dict:
    """Return a sufficient answer or the best grounded fallback candidate."""
    if (
        state.get("tool") == "direct"
        and state.get("evaluation") is None
        and state.get("answer")
    ):
        return {
            "trace": [
                _step(
                    "finalize",
                    "Returning the direct answer that passed the confidence gate.",
                )
            ]
        }

    ev = state.get("evaluation")

    if (
        ev
        and ev.get("sufficient")
        and ev.get("grounded", True)
    ):
        return {
            "trace": [
                _step(
                    "finalize",
                    "Returning the sufficient answer.",
                )
            ]
        }

    chosen = state.get("best") or {
        "answer": state.get("answer", ""),
        "tool": state.get("tool"),
        "sources": state.get("sources", []),
        "evaluation": ev,
        "notices": state.get("notices", []),
    }

    answer = chosen.get("answer", "")
    chosen_tool = chosen.get("tool")

    note = {
        "rag": (
            "Note: your documents may not fully cover this question. "
            "The answer is limited to what they contain."
        ),
        "web_search": (
            "Note: the web results may not fully answer this question. "
            "Verify important claims against a primary source."
        ),
        "direct": (
            "Note: this answer comes from the model's own knowledge and "
            "could not be fully verified against a source."
        ),
    }.get(chosen_tool)

    if answer and note:
        answer = f"{answer}\n\n{note}"

    return {
        "answer": answer,
        "tool": chosen_tool,
        "sources": chosen.get("sources", []),
        "evaluation": chosen.get("evaluation"),
        "notices": chosen.get("notices", []),
        "trace": [
            _step(
                "finalize",
                "No source fully answered; returning the best available candidate.",
            )
        ],
    }