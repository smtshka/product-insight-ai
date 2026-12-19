import { useEffect, useRef, useState } from "react";
import type { Run } from "./RunScreen";
import { sources } from "./ReviewEditor";
import "./cards.css";

type Evidence = {
  review_id: string; source_row: number; original_text: string; quote: string;
  source: keyof typeof sources; start: number; end: number;
};
type Fields = { hypothesis: string; question: string; selected_review_ids: string[] };
type Card = Fields & {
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

export function ResearchCard({ run, issueId, close, reload }: {
  run: Run; issueId: string; close: () => void; reload: (revision: number) => void;
}) {
  const url = "/api/v1/runs/" + run.run_id + "/cards/" + issueId;
  const dialog = useRef<HTMLDialogElement>(null);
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

  useEffect(() => {
    const node = dialog.current!;
    const controller = new AbortController();
    node.showModal();
    void load(controller.signal);
    return () => { controller.abort(); node.close(); };
  }, [url]);

  async function apply(action: "draft" | "verified" | "export") {
    if (!form || !card || busy) return;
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
        dialog.current?.scrollTo(0,0);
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

  const dirty = card && form && different(card, form);
  const ids = form?.selected_review_ids ?? [];
  const ready = ids.length >= 2 && form?.hypothesis.trim() && form.question.trim();
  const tooLong = form && [form.hypothesis, form.question].some(s => Array.from(s).length > 500);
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
      {conflict && <div className="conflict" role="alert">
        Данные изменились. В полях сохранён ваш вариант. Проверьте выбор цитат заново.
        <p>Сейчас сохранено · {card.hypothesis} · {card.question}</p>
        <p>Строки · {card.evidence.filter(e => card.selected_review_ids.includes(e.review_id)).map(e => e.source_row).join(", ") || "нет"}</p>
        <button className="link" disabled={busy} onClick={() => {
          setForm(inputs(card)); setConflict(false);
        }}>Взять сохранённую версию</button>
      </div>}
      <div className="observation">
        <b>Наблюдение</b>
        <p>{card.observation}</p>
        <small>Разобрано {card.coverage.total_count} из {card.eligible_count} · Вручную {card.coverage.manual_count}</small>
        <p className="provenance">Числа рассчитаны программно. {card.mode === "demo"
          ? "Автоматические назначения в демо-режиме получены по правилам."
          : "Автоматические назначения и цитаты предложены моделью."}</p>
      </div>
      {card.coverage.machine_count < card.eligible_count && <div className="conflict">
        Неполная автоматическая обработка · {card.coverage.machine_count} из {card.eligible_count}.
      </div>}
      <h3>Подтверждающие цитаты · {ids.length} из {card.evidence.length}</h3>
      <p>{card.evidence.length < 2 ? "Для подтверждения нужны отзывы из двух разных строк." :
        "Выберите хотя бы две цитаты. Проверьте их смысл по оригиналам."}</p>
      <div className="evidence-list">
        {card.evidence.map(e => <div key={e.review_id}>
          <label><input type="checkbox" checked={ids.includes(e.review_id)} disabled={busy}
            onChange={event => change({ selected_review_ids: event.target.checked ?
              [...ids, e.review_id] : ids.filter(id => id !== e.review_id) })}/>
            <span>«{e.quote}»<small data-source={e.source}>Строка № {e.source_row} · {sources[e.source]}</small></span>
          </label>
          <details><summary>Исходный отзыв</summary><p>{e.original_text}</p></details>
        </div>)}
      </div>
      <label htmlFor="hypothesis">Исследовательская гипотеза</label>
      <textarea id="hypothesis" rows={3} disabled={busy} value={form.hypothesis}
        onChange={e => change({ hypothesis: e.target.value })}/>
      <label htmlFor="question">Вопрос для исследования</label>
      <textarea id="question" rows={2} disabled={busy} value={form.question} onChange={e => change({ question: e.target.value })}/>
      <p>{tooLong ? "Сократите каждый текст до 500 символов." :
        !form.hypothesis.trim() || !form.question.trim() ? "Для подтверждения заполните оба поля." :
        dirty && card.state === "verified" ? "Сохранение изменений снимет подтверждение." :
        dirty ? "Сохраните черновик перед подтверждением." : "Гипотезу предстоит проверить в исследовании."}</p>
    </div>}
    <div className="edit-footer">
      {error && <div role="alert">{error} <button className="link" onClick={() => load()}>Обновить</button></div>}
      {busy ? <span role="status">Загрузка…</span> : notice && <span role="status">{notice}</span>}
      {card && form && <>
        <button disabled={busy} onClick={close}>{dirty ? "Отмена" : "Закрыть"}</button>
        {dirty ? <button className="primary" disabled={busy || tooLong} onClick={() => apply("draft")}>
          {conflict ? "Сохранить мой вариант" : "Сохранить черновик"}</button> :
          card.state === "verified" ? <button className="primary" disabled={busy} onClick={() => apply("export")}>
            Скачать TXT</button> :
          <button className="primary" disabled={busy || !ready} onClick={() => apply("verified")}>
            Подтвердить</button>}
      </>}
    </div>
  </dialog>;
}
