import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { Run } from "./RunScreen";
import { sources } from "./ReviewEditor";
import "./cards.css";

type Evidence = {
  review_id: string; source_row: number; original_text: string; quote: string;
  source: keyof typeof sources; start: number; end: number;
};
type Fields = { hypothesis: string; question: string; selected_review_ids: string[] };
export type Card = Fields & {
  mode: "demo" | "live";
  title: string; state: "draft" | "verified"; revision: number; observation: string;
  evidence: Evidence[]; coverage: Run["coverage"]; eligible_count: number;
};

function inputs(card: Card): Fields {
  const { hypothesis, question, selected_review_ids } = card;
  return { hypothesis, question, selected_review_ids };
}

function different(card: Card, form: Fields) {
  return form.hypothesis !== card.hypothesis || form.question !== card.question ||
    form.selected_review_ids.length !== card.selected_review_ids.length ||
    form.selected_review_ids.some(id => !card.selected_review_ids.includes(id));
}

function confirmationHint(card: Card, form: Fields, dirty: boolean, tooLong: boolean) {
  if (tooLong) return "Сократите каждый текст до 500 символов.";
  if (dirty && card.state === "verified") return "Сохранение изменений снимет подтверждение.";
  if (dirty) return "Для подтверждения сначала сохраните черновик.";
  if (card.state === "verified") return "";
  if (card.evidence.length < 2) return "Для подтверждения нужны два разных отзыва в группе.";
  if (form.selected_review_ids.length < 2) return "Выберите цитаты из двух разных отзывов.";
  if (!form.hypothesis.trim() || !form.question.trim()) return "Заполните гипотезу и вопрос.";
  return "";
}

export function ResearchCard({ run, issueId, close, reload }: {
  run: Run; issueId: string; close: () => void; reload: (revision: number) => void;
}) {
  const url = "/api/v1/runs/" + run.run_id + "/cards/" + issueId;
  const dialog = useRef<HTMLDialogElement>(null);
  const pendingAction = useRef(false);
  const [card, setCard] = useState<Card>();
  const [form, setForm] = useState<Fields>();
  const [busy, setBusy] = useState(true);
  const [conflict, setConflict] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function load(signal?: AbortSignal, minimum = run.revision) {
    setBusy(true);
    setError("");
    try {
      const timeout = AbortSignal.timeout(15000);
      const response = await fetch(url, { cache: "no-store", signal: signal ? AbortSignal.any([signal, timeout]) : timeout });
      const value = await response.json();
      if (signal?.aborted) return;
      if (!response.ok) { setError(value.error.message); return; }
      const fresh: Card = value;
      if (fresh.revision < minimum) { setError("Версия устарела. Обновите карточку."); return; }
      setCard(fresh);
      if (fresh.revision > run.revision) reload(fresh.revision);
      if (card && form && different(card, form)) {
        // Never reselect an evidence span that was removed or changed in another tab.
        const selected = form.selected_review_ids.filter(id => {
          const old = card.evidence.find(e => e.review_id === id);
          return fresh.evidence.some(e => e.review_id === id && e.start === old?.start && e.end === old.end);
        });
        setForm({ ...form, selected_review_ids: selected });
        setConflict(true);
      } else {
        setForm(inputs(fresh));
        if (card) setNotice("Карточка обновлена. Проверьте текущую версию.");
      }
    } catch {
      if (!signal?.aborted) setError("Не удалось загрузить карточку. Проверьте соединение.");
    } finally { if (!signal?.aborted) setBusy(false); }
  }

  // Close while the dialog is still connected so native focus restoration works.
  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [url]);

  // The submit button is disabled during a request and may be replaced on success.
  useLayoutEffect(() => {
    if (busy || !pendingAction.current) return;
    pendingAction.current = false;
    const node = dialog.current!;
    const target = node.querySelector<HTMLElement>('[role="alert"]') ??
      node.querySelector<HTMLElement>(".primary:enabled") ??
      node.querySelector<HTMLElement>(".card-feedback");
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "nearest" });
  }, [busy]);

  async function apply(action: "draft" | "verified" | "export") {
    if (!form || !card || busy) return;
    pendingAction.current = true;
    setBusy(true);
    setNotice("");
    setError("");
    try {
      const response = action === "export" ?
        await fetch(url + "/export?revision=" + card.revision, { cache: "no-store", signal: AbortSignal.timeout(15000) }) :
        await fetch(url, {
          method: "PUT", headers: { "Content-Type": "application/json", "X-Product-Insight": "1" },
          signal: AbortSignal.timeout(15000),
          body: JSON.stringify({ ...form, expected_revision: card.revision, state: action }),
        });
      if (response.status === 409) {
        const { error } = await response.json();
        await load(undefined, error.current_revision);
      } else if (!response.ok) {
        setError((await response.json()).error.message);
      } else if (action === "export") {
        const link = document.createElement("a");
        link.href = URL.createObjectURL(await response.blob());
        link.download = "insight-" + issueId + "-v" + card.revision + ".txt";
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 30000);
      } else {
        const result = await response.json();
        setCard(result.card);
        setForm(inputs(result.card));
        setConflict(false);
        reload(result.revision);
        setNotice(result.card.state === "verified" ? "Карточка подтверждена." : "Черновик сохранён.");
      }
    } catch { setError("Не удалось получить ответ сервера. Проверьте соединение и повторите действие."); }
    finally { setBusy(false); }
  }

  const dirty = !!(card && form && different(card, form));
  const ids = form?.selected_review_ids ?? [];
  const tooLong = !!form && [form.hypothesis, form.question].some(s => Array.from(s).length > 500);
  const hint = card && form ? confirmationHint(card, form, dirty, tooLong) : "";
  function change(values: Partial<Fields>) {
    if (form) setForm({ ...form, ...values });
    setNotice("");
  }

  return <dialog ref={dialog} className="editor research" aria-labelledby="card-heading"
    onCancel={event => { event.preventDefault(); if (!busy) close(); }}>
    <div className="edit-head">
      <h2 id="card-heading">Карточка проблемы</h2>
      <button aria-label="Закрыть" disabled={busy} onClick={close}>×</button>
    </div>
    {card && form && <div className="edit-body">
      <small>{card.mode === "demo" ? "Демо-режим" : "Live · Модель"} · Версия {card.revision} · {card.state === "verified" ? "Подтверждена" : "Черновик"}</small>
      <h3 className="card-title">{card.title}</h3>
      {conflict && <div className="conflict" role="alert" tabIndex={-1}>
        Данные изменились. В полях сохранён ваш вариант. Проверьте выбор цитат заново.
        <p>Сейчас сохранено · {card.hypothesis} · {card.question}</p>
        <p>Строки · {card.evidence.filter(e => card.selected_review_ids.includes(e.review_id)).map(e => e.source_row).join(", ") || "нет"}</p>
        <button className="link" disabled={busy} onClick={() => {
          setForm(inputs(card)); setConflict(false);
        }}>Взять сохранённую версию</button>
      </div>}
      <section className="observation" aria-labelledby="observations-title">
        <h3 id="observations-title">Наблюдения и доказательства</h3>
        <div className="quote-heading">
          <strong>Выбрано цитат · {ids.length} из {card.evidence.length}</strong>
          <small>Сверьте смысл цитат с оригиналами.</small>
        </div>
        <div className="evidence-list">
          {card.evidence.map(e => <div key={e.review_id}>
            <label><input type="checkbox" checked={ids.includes(e.review_id)} disabled={busy}
              onChange={event => change({ selected_review_ids: event.target.checked ?
                [...ids, e.review_id] : ids.filter(id => id !== e.review_id) })}/>
              <span>«{e.quote}»<small data-source={e.source}>Строка № {e.source_row} · {sources[e.source]}</small></span>
            </label>
            <details><summary>Исходный отзыв</summary><p>{Array.from(e.original_text).slice(0,e.start).join("")}<mark>{e.quote}</mark>{Array.from(e.original_text).slice(e.end).join("")}</p></details>
          </div>)}
        </div>
        <div className="finding">
          <h4>Наблюдение</h4>
          <p>{card.observation.replace(/(\d) %/g, "$1\u00a0%")}</p>
          <small>Разобрано {card.coverage.total_count} из {card.eligible_count} · Вручную {card.coverage.manual_count}</small>
          {card.coverage.machine_count < card.eligible_count && <div className="conflict">
            Неполная автоматическая обработка · {card.coverage.machine_count} из {card.eligible_count}.
          </div>}
          <p className="provenance">Числа рассчитаны программно. {card.mode === "demo"
            ? "Автоматические назначения в демо-режиме получены по правилам."
            : "Автоматические назначения и цитаты предложены моделью."}</p>
        </div>
      </section>
      <section className="assumptions" aria-labelledby="assumptions-title">
        <h3 id="assumptions-title">Предположения для проверки</h3>
        <p id="hypothesis-note">Гипотеза ещё не проверена.</p>
        <div className="research-fields">
          <div>
            <label htmlFor="hypothesis">Исследовательская гипотеза</label>
            <textarea id="hypothesis" aria-describedby="hypothesis-note" rows={3} disabled={busy} value={form.hypothesis}
              onChange={e => change({ hypothesis: e.target.value })}/>
          </div>
          <div>
            <label htmlFor="question">Вопрос для исследования</label>
            <textarea id="question" rows={3} disabled={busy} value={form.question}
              onChange={e => change({ question: e.target.value })}/>
          </div>
        </div>
      </section>
    </div>}
    <div className="edit-footer">
      {error && <div role="alert" tabIndex={-1}>{error} <button className="link" onClick={() => load()}>Обновить</button></div>}
      <div className="card-feedback" role="status" tabIndex={-1}>
        {busy ? "Загрузка…" : notice && <span>{notice}</span>}
        {card?.state === "verified" && !dirty && !busy &&
          <div>При изменении состава группы, цитат или текста карточка вернётся в черновики. Для TXT снова потребуется подтверждение.</div>}
        <div id="card-hint">{!busy && hint}</div>
      </div>
      {card && form && <>
        <button disabled={busy} onClick={close}>{dirty ? "Отмена" : "Закрыть"}</button>
        {dirty ? <button className="primary" aria-describedby="card-hint" disabled={busy || tooLong} onClick={() => apply("draft")}>
          {conflict ? "Сохранить мой вариант" : "Сохранить черновик"}</button> :
          card.state === "verified" ? <button className="primary" disabled={busy} onClick={() => apply("export")}>
            Скачать TXT</button> :
          <button className="primary" aria-describedby="card-hint" disabled={busy || !!hint} onClick={() => apply("verified")}>
            Подтвердить</button>}
      </>}
    </div>
  </dialog>;
}
