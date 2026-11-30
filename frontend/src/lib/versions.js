/** Edit / regenerate / version flipping for one exchange (a user message and the reply after it), as pure functions
    over the chat's message list. Only the exchange's own two messages are ever touched; later messages keep their
    place. Framework-free (backend/tests/test_frontend_logic.py runs it under node). */

const TEMP_ID = /^[uae]-/;   // ids the page made up before the server named the message

/** The message is saved on the server (not a placeholder, a pending answer or an error note). */
export const isSaved = (m) => !!m && m.id != null && !TEMP_ID.test(String(m.id)) && !m.pending && !m.error;

/** The id of the user message of the exchange whose reply is `assistantId` (the user message right before it). */
export function exchangeUserId(messages, assistantId) {
  const i = messages.findIndex((m) => m.id === assistantId);
  for (let j = i - 1; j >= 0; j -= 1) if (messages[j].sender === 'user') return messages[j].id;
  return null;
}

/** Edit / Regenerate / version arrows are offered on saved messages while nothing is being answered in the chat. */
export const canAct = (msg, busy) => !busy && isSaved(msg);

export const versionCount = (m) => m?.versionCount ?? 1;
export const versionLabel = (m) => `${m?.activeVersion ?? 1}/${versionCount(m)}`;

/** The version number one step `dir` (-1 or +1) from the active one, or null at either end. */
export function stepVersion(m, dir) {
  const next = (m?.activeVersion ?? 1) + dir;
  return next >= 1 && next <= versionCount(m) ? next : null;
}

/** Save is allowed for a non-empty text that differs from the current one. */
export const canSaveEdit = (draft, current) => draft.trim() !== '' && draft.trim() !== (current ?? '').trim();

const mapExchange = (messages, userId, assistantId, fn) =>
  messages.map((m) => (m.id === userId || m.id === assistantId ? fn(m) : m));

/** The exchange starts being answered again: its reply becomes a pending bubble in the same place (the old one is
    kept in `previous`); for an edit the user message shows the new text meanwhile. */
export function startReplace(messages, { userId, assistantId, text = null }) {
  return mapExchange(messages, userId, assistantId, (m) => {
    if (m.id === assistantId) return { id: assistantId, sender: 'agent', pending: true, steps: [], status: null, draft: '', previous: m };
    return text == null ? m : { ...m, text, previous: m };
  });
}

/** Update the exchange's pending reply (status, steps, draft). */
export const updatePendingReply = (messages, assistantId, fn) =>
  messages.map((m) => (m.id === assistantId && m.pending ? fn(m) : m));

/** The run finished: `answer` (a message built from the final event) replaces the pending reply, and the user
    message gets its new text and version. Everything else is returned as it was. */
export function finishReplace(messages, { userId, assistantId, version, userText = null, kind, answer }) {
  return mapExchange(messages, userId, assistantId, (m) => {
    const had = versionCount(m.previous || m);
    const v = version ?? had + 1;   // a final rebuilt from the saved message carries no version: it is the newest
    const count = Math.max(had, v);
    if (m.id === assistantId) return { ...answer, id: assistantId, regenerated: true, versionCount: count, activeVersion: v };
    const { previous, ...rest } = m;
    return { ...rest, text: userText ?? m.text, edited: kind === 'edit' ? true : m.edited, versionCount: count, activeVersion: v };
  });
}

/** The run failed: the previous versions come back, with a short note under the reply. */
export function failReplace(messages, { userId, assistantId, error }) {
  return mapExchange(messages, userId, assistantId, (m) => {
    const back = m.previous || m;
    return m.id === assistantId ? { ...back, replaceError: error } : back;
  });
}

/** A version flip answered: both messages of the exchange are swapped for the server's, by id. */
export function applyVersion(messages, userMessage, assistantMessage) {
  return messages.map((m) => (m.id === userMessage.id ? userMessage : m.id === assistantMessage.id ? assistantMessage : m));
}

/** The text of the updated user message in a final event (the contract says it is carried; tolerate its shapes). */
export function userTextFromFinal(data) {
  if (typeof data?.user_content === 'string') return data.user_content;   // what the server sends
  const u = data?.user_message;
  if (typeof u === 'string') return u;
  return u?.content ?? u?.text ?? data?.user_message_text ?? data?.user_text ?? null;
}

/** An agent message from a `final` event's payload. */
export const answerFromFinal = (data) => ({
  id: data.message_id,
  sender: 'agent',
  text: data.answer,
  tool: data.tool,
  sources: data.sources,
  notices: data.notices,
  trace: data.trace,
  rewrittenQueries: data.rewritten_queries,
  evaluation: data.evaluation,
  latencyMs: data.latency_ms,
  actions: data.actions || [],
});

/** The short sentence for a failed edit / regenerate / flip. */
export function replaceErrorText(err) {
  if (err?.status === 409) return 'Another answer is being written in this chat. Try again when it is done.';
  if (err?.status === 404) return 'That message no longer exists.';
  if (err?.status === 400) return err.message || 'That edit is not allowed.';
  if (err?.status === 0) return 'Could not reach the server.';
  return err?.message || 'Something went wrong.';
}
