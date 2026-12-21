import { useLayoutEffect, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import type { Issue, Review, Run } from "./RunScreen";

export const reasons = { no_complaint: "Без жалобы", ambiguous: "Неоднозначно", outside_taxonomy: "Вне справочника" };
export const sources = { manual: "Вручную", demo: "Правила демо", live: "Модель" };
export type Problem = { issue_id: string; start: number; end: number; quote: string; source: keyof typeof sources };
export type Decision = { reason: keyof typeof reasons | null; problems: Problem[]; source_row: number };
type CardHistory = {
  title: string; state: "verified" | "draft"; hypothesis: string; question: string; selected_rows: number[];
};
type RecordState = CardHistory | (Decision & { affected_cards?: { issue_id: string; state: string }[] });
export type Edit = { revision: number; created_at: string; actor: string; before_json: RecordState; after_json: RecordState };
export type Result = { revision: number; summary: Run; review: Review; affected_issue_ids: string[]; affected_cards: { issue_id: string }[] };

const title = (issues: Issue[], id: string) => issues.find(issue => issue.issue_id === id)?.title;

export function reasonLabel({ reason, problems }: Decision) {
  if (!reason) return null;
  if (!problems.length) return reasons[reason];
  return reason === "outside_taxonomy" ? "Ещё одна жалоба вне справочника" : "Ещё одна жалоба неоднозначна";
}

function DecisionView({ state, issues }: { state: RecordState; issues: Issue[] }) {
  if ("title" in state) return <div className="decision">
    <b>{state.state === "verified" ? "Подтверждена" : "Черновик"}</b>
    <span>Цитаты из строк · {state.selected_rows.join(", ") || "не выбраны"}</span>
    <p>Гипотеза · {state.hypothesis || "—"}</p><p>Вопрос · {state.question || "—"}</p>
  </div>;
  return <div className="decision">
    {state.problems.map(p => <div key={p.issue_id}>
      <b>{title(issues, p.issue_id)}</b> · {sources[p.source]}
      <p>«{p.quote}» <small>Символы {p.start+1}–{p.end}</small></p>
    </div>)}
    {state.reason && <span>{reasonLabel(state)}</span>}
    {!state.reason && !state.problems.length && "Без решения"}
    {state.affected_cards?.map(card => <small key={card.issue_id}>
      {title(issues, card.issue_id)} · {card.state === "verified" ? "подтверждена" : "черновик"}
    </small>)}
  </div>;
}

export function EditLog({ edits, issues }: { edits: Edit[]; issues: Issue[] }) {
  return <details className="edit-log">
    <summary>История правок <span>{edits.length}</span></summary>
    {!edits.length && <p>Ручных изменений пока нет.</p>}
    {edits.slice().reverse().map(e => <div className="event" key={e.revision}>
      <b>{"title" in e.after_json ? "Карточка · " + e.after_json.title : "Строка № " + e.after_json.source_row}</b> · Версия {e.revision}
      <small>{new Date(e.created_at).toLocaleString("ru-RU")} · {e.actor}</small>
      <div className="compare">
        <div><small>Было</small><DecisionView issues={issues} state={e.before_json}/></div>
        <span aria-hidden="true">→</span>
        <div><small>Стало</small><DecisionView issues={issues} state={e.after_json}/></div>
      </div>
    </div>)}
  </details>;
}

// Textareas count UTF-16 units and normalize CRLF to LF. The server slices the original by code point.
function offset(chars: string[], units: number) {
  let index = 0;
  while (units > 0 && index < chars.length) {
    const ch = chars[index++];
    if (ch === "\r" && chars[index] === "\n") index++;
    units -= ch.length;
  }
  return units === 0 ? index : -1;
}

// Chrome may leave the caret stationary in a read-only textarea. Move by
// grapheme so Shift+Arrow never splits an emoji or a combining sequence.
function moveCaret(event: KeyboardEvent<HTMLTextAreaElement>) {
  if (event.altKey || event.ctrlKey || event.metaKey ||
      !["ArrowLeft", "ArrowRight"].includes(event.key) || !("Segmenter" in Intl)) return;
  event.preventDefault();
  const field = event.currentTarget;
  const { selectionStart: a, selectionEnd: b, selectionDirection, value } = field;
  const right = event.key === "ArrowRight";
  if (a !== b && !event.shiftKey) {
    const position = right ? b : a;
    field.setSelectionRange(position, position);
    return;
  }
  const [anchor, focus] = selectionDirection === "backward" ? [b, a] : [a, b];
  const segments = new Intl.Segmenter("ru", { granularity: "grapheme" }).segment(value);
  const part = segments.containing(right ? focus : focus - 1);
  if (!part) return;
  const next = right ? part.index + part.segment.length : part.index;
  const fixed = event.shiftKey ? anchor : next;
  field.setSelectionRange(Math.min(fixed,next), Math.max(fixed,next), next < fixed ? "backward" : "forward");
}

export function ReviewEditor({ initial, current, version, run, cancel, saved, reload, syncError }: {
  initial: Review; current: Review; version: number; run: Run; cancel: () => void;
  saved: (value: Result) => void; reload: (version: number) => void; syncError: string;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const marker = useRef<HTMLDivElement>(null);
  const [problems, setProblems] = useState(initial.problems);
  const [reason, setReason] = useState(initial.reason);
  const [key, setKey] = useState("");
  const [selection, setSelection] = useState({ start: 0, end: 0 });
  const [waitingFor, setWaitingFor] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const conflict = version !== run.revision || waitingFor > version;
  const waiting = waitingFor > run.revision;
  const original = initial.original_text ?? "";
  const chars = Array.from(original);
  const { start, end } = selection;
  const quote = chars.slice(start, end).join("");
  const valid = start >= 0 && end > start && end-start <= 120 && !!quote.trim();
  const available = run.issues.filter(i => !problems.some(p => p.issue_id === i.issue_id));
  const originalLink = (p: Problem) => initial.problems.find(link =>
    link.issue_id === p.issue_id && link.start === p.start && link.end === p.end);
  const dirty = reason !== initial.reason || problems.length !== initial.problems.length ||
    problems.some(p => !originalLink(p));

  // Close before React detaches the dialog to restore focus to the edited row.
  useLayoutEffect(() => {
    const node = dialog.current!;
    const field = input.current!;
    // Native select also covers selection handles and programmatic selection
    // without depending on React's keyboard and pointer event synthesis.
    field.addEventListener("select", capture);
    node.showModal();
    return () => {
      field.removeEventListener("select", capture);
      node.close();
    };
  }, []);

  function capture() {
    const field = input.current!;
    setSelection({ start: offset(chars, field.selectionStart), end: offset(chars, field.selectionEnd) });
  }

  function attribution(p: Problem) {
    const same = originalLink(p);
    return same ? <small data-source={same.source}>{sources[same.source]}</small> :
      <small className="pending-link">Не сохранено</small>;
  }

  function assign(id: string) {
    if (!valid || !id) return;
    const existing = current.problems.find(p => p.issue_id === id && p.start === start && p.end === end);
    const next: Problem = existing ?? { issue_id: id, start, end, quote, source: "manual" };
    setProblems(prev => [...prev.filter(p => p.issue_id !== id), next]);
    // The reason for an empty decision is not evidence of another complaint.
    if (!problems.length) setReason(null);
    setKey("");
    setError("");
  }

  async function submit() {
    if (saving || waiting) return;
    setSaving(true);
    setError("");
    try {
      const response = await fetch("/api/v1/runs/" + run.run_id + "/reviews/" + initial.id, {
        method: "PUT",
        headers: { "Content-Type": "application/json", "X-Product-Insight": "1" },
        signal: AbortSignal.timeout(15000),
        body: JSON.stringify({ expected_revision: run.revision, reason,
          problems: problems.map(({ issue_id, start, end }) => ({ issue_id, start, end })) }),
      });
      const value = await response.json();
      if (response.status === 409 && value.error.code === "revision_conflict") {
        setWaitingFor(value.error.current_revision);
        reload(value.error.current_revision);
        dialog.current?.scrollTo(0,0);
      } else if (!response.ok) {
        setError(value.error.message);
      } else {
        saved(value);
      }
    } catch { setError("Сервер не подтвердил сохранение. Черновик сохранён в этом окне. Повторите запрос."); }
    finally { setSaving(false); }
  }

  return <dialog className="editor" ref={dialog} aria-labelledby="edit-title"
    onCancel={e => { e.preventDefault(); if (!saving) cancel(); }}>
    <div className="edit-head"><h2 id="edit-title">Проверка отзыва <span>№ {initial.source_row}</span></h2>
      <button aria-label="Закрыть" disabled={saving} onClick={cancel}>×</button></div>
    <div className="edit-body">
      {conflict && <div role="alert" className="conflict">
        <b>Другая вкладка изменила разбор</b>
        {waiting ? <p>{syncError || "Загружаем актуальную версию…"}</p> : <>
          <p>Сохранена версия {run.revision}. Ниже показан ваш черновик. Повторное применение заменит все назначения этой строки.</p>
          <DecisionView state={current} issues={run.issues} />
        </>}
      </div>}
      <label htmlFor="evidence">Исходный отзыв <small>{chars.length} симв. · только чтение</small></label>
      <p id="quote-guide">Выделите фрагмент в оригинале, затем замените цитату у нужной проблемы или добавьте назначение.</p>
      <div className="original-range">
        {/* Paint only the background on blur. The native textarea owns selection and scrolling. */}
        <div ref={marker} className="range-marker" aria-hidden="true">
          {valid ? <>{chars.slice(0,start).join("")}<mark>{quote}</mark>{chars.slice(end).join("")}</> : original}
        </div>
        <textarea id="evidence" readOnly ref={input} value={original} rows={3}
          aria-describedby="quote-guide quote-size"
          onScroll={e => { if (marker.current) marker.current.scrollTop = e.currentTarget.scrollTop; }}
          onKeyDown={moveCaret} onKeyUp={capture} onMouseUp={capture}/>
      </div>
      <div className="selection">
        <span role="status" id="quote-size">Выделено {start < 0 || end < 0 ? "—" : end-start} · Лимит цитаты 120 симв.
          {!valid && start !== end && <b> {end-start > 120 ? "Сократите выделение." : "Выберите непустой текст."}</b>}</span>
        {chars.length <= 120 && <button onClick={() => { input.current?.select(); capture(); }}>Выделить весь отзыв</button>}
      </div>
      {valid && <div className="chosen">Выделено · <mark>«{quote}»</mark></div>}
      <h3>{conflict ? "Ваш вариант" : "Назначенные проблемы"}</h3>
      {problems.length === 0 && <p>Назначений нет. Добавьте проблему или выберите причину ниже.</p>}
      {problems.map(p => <div className="binding" key={p.issue_id}>
        <div><b id={"issue-" + p.issue_id}>{title(run.issues,p.issue_id)}</b> {attribution(p)}
          <p>«{p.quote}»</p></div>
        <div className="actions">
          <button aria-describedby={"issue-" + p.issue_id} disabled={!valid || saving} onClick={() => assign(p.issue_id)}>Заменить цитату</button>
          <button aria-describedby={"issue-" + p.issue_id} disabled={saving} onClick={() => setProblems(problems.filter(x => x !== p))}>Удалить</button>
        </div>
      </div>)}
      {!!available.length && <div className="attach">
        <select aria-label="Добавить проблему" disabled={saving} value={key} onChange={e => setKey(e.target.value)}>
          <option value="">Выберите проблему</option>
          {available.map(i => <option key={i.issue_id} value={i.issue_id}>{i.title}</option>)}
        </select>
        <button disabled={!key || !valid || saving} onClick={() => assign(key)}>+ Добавить</button>
      </div>}
      {key && <p>{available.find(i => i.issue_id === key)?.definition}</p>}
      <label htmlFor="reason">{problems.length ? "Есть ещё жалоба без назначения?" : "Причина отсутствия назначений"}</label>
      <select id="reason" value={reason ?? ""} disabled={saving}
        onChange={e => setReason(e.target.value as Review["reason"] || null)}>
        <option value="">{problems.length ? "Нет" : "Выберите причину"}</option>
        {!problems.length && <option value="no_complaint">{reasons.no_complaint}</option>}
        <option value="ambiguous">{reasons.ambiguous}</option>
        <option value="outside_taxonomy">{reasons.outside_taxonomy}</option>
      </select>
      {run.groups.some(g => g.card_state === "verified" && [...initial.problems, ...problems].some(p => p.issue_id === g.issue_id)) &&
        <p className="reset-hint">Изменение назначения или цитаты снимет подтверждение затронутой карточки.</p>}
    </div>
    <div className="edit-footer">
      {dirty && !saving && !error && <span className="unsaved" role="status">Изменено · не сохранено</span>}
      {error && <div className="import-error" role="alert">{error}</div>}
      <button disabled={saving} onClick={cancel}>Отмена</button>
      <button className="primary" disabled={saving || waiting || (!problems.length && !reason)} onClick={submit}>
        {saving ? "Сохраняем…" : conflict ? "Применить мой вариант" : "Сохранить правку"}
      </button>
    </div>
  </dialog>;
}
