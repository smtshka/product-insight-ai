import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { EditLog, ReviewEditor, reasonLabel, sources as origins } from "./ReviewEditor";
import type { Decision, Edit, Result } from "./ReviewEditor";
import "./edits.css";
import { ResearchCard, type Card } from "./ResearchCard";
import { Glyph } from "./ImportScreen";

const states = {
  queued: "В очереди", running: "Обработка", completed: "Завершён",
  partial: "Частично завершён", failed: "Ошибка обработки",
};
type Entry = {
  run_id: string; created_at: string; period_from: string; period_to: string;
  status: keyof typeof states; eligible_count: number; revision: number; mode: "demo" | "live";
  coverage: {
    machine_count: number; manual_count: number; total_count: number; remaining_count: number;
    machine_pct: number; total_pct: number;
  };
  counts: { pending: number; processing: number; failed: number; budget_exceeded: number };
  duplicate_policy: "first_only" | "keep_all";
  stop_reason: string | null;
};
export type Issue = { issue_id: string; title: string; category: string; definition: string };
export type Run = Entry & {
  budget?: { call_limit: number; used_calls: number; reserved_calls: number; confirmed_tokens: number; on_hold: boolean } | null;
  groups: (Issue & { count: number; share_pct: number; card_state: 'verified' | 'draft' })[];
  issues: Issue[]; needs_review_count: number;
  excluded_counts: { invalid: number; excluded_duplicate: number };
};
const statuses = {
  pending: "Ожидает", processing: "В обработке", failed: "Ошибка обработки",
  budget_exceeded: "Исчерпан бюджет", excluded_duplicate: "Исключён дубликат", invalid: "Исключено",
};
export type Review = Decision & {
  id: string; source_row: number; original_text: string | null; duplicate_row: number | null;
  manual_at: string | null; classified: boolean; error_type: string | null; needs_review: boolean; exclusion_reason: string | null;
  status: keyof typeof statuses | "succeeded";
};
type Report = { run: Run; rows: Review[]; edits?: Edit[] };
const active = (r: Entry) => r.status === "queued" || r.status === "running";
const date = (d: string) => d.split("-").reverse().join(".");
const period = (r: Entry) => date(r.period_from) + " – " + date(r.period_to);
const created = (r: Entry) => new Date(r.created_at).toLocaleString("ru-RU", {
  day: "numeric", month: "long", hour: "2-digit", minute: "2-digit",
});

class StaleResponse extends Error {}
class AccessError extends Error {}
class RateLimitError extends Error {}

// The public API shares a limit across screens. Only the deadline survives navigation.
let retryAt = 0;
const limitMessage = "Слишком много запросов. Обновление продолжится автоматически после паузы.";

function retryDelay(headers: Headers) {
  const value = headers.get("Retry-After")?.trim() ?? "";
  if (/^\d+$/.test(value)) {
    const ms = Number(value) * 1000;
    if (Number.isSafeInteger(ms)) return Math.max(2000, ms);
  } else {
    const date = new Date(value);
    if (Number.isFinite(date.getTime()) && date.toUTCString() === value) {
      const serverTime = Date.parse(headers.get("Date") ?? "");
      return Math.max(2000, date.getTime() - (Number.isFinite(serverTime) ? serverTime : Date.now()));
    }
  }
  return 60000; // Public sliding window, including absent or malformed headers.
}

async function get<T,>(url: string, signal: AbortSignal): Promise<T> {
  const response = await fetch("/api/v1/runs" + url, { signal, cache: "no-store" });
  if (response.status === 429 && !signal.aborted) {
    retryAt = Math.max(retryAt, performance.now() + retryDelay(response.headers));
    throw new RateLimitError();
  }
  if (response.status === 401) throw new AccessError("Сессия истекла. Обновите страницу для нового импорта.");
  if (response.status === 404) throw new AccessError("Запуск недоступен в этой сессии.");
  if (!response.ok) throw Error();
  return response.json();
}

// One outstanding poll per screen. Never merge rows and summary from different revisions.
function usePolling<T>(read: (signal: AbortSignal) => Promise<T>, more: (data: T) => boolean, refresh = 0) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  useEffect(() => {
    let closed = false;
    let timer: number;
    let request: AbortController | undefined;
    function waitForLimit() {
      const remaining = retryAt - performance.now();
      if (remaining <= 0) return false;
      setError(limitMessage);
      timer = window.setTimeout(poll, Math.min(Math.ceil(remaining), 2_147_483_647));
      return true;
    }
    async function poll() {
      if (closed || waitForLimit()) return;
      request = new AbortController();
      const timeout = window.setTimeout(() => request?.abort(), 10000);
      try {
        const next = await read(request.signal);
        if (closed) return;
        setData(next);
        setError("");
        if (!more(next)) return;
      } catch (e) {
        if (closed) return;
        if (e instanceof AccessError) {
          setData(undefined);
          setError(e.message);
          return;
        }
        if (waitForLimit()) return;
        if (!(e instanceof StaleResponse || e instanceof RateLimitError)) {
          setError("Нет связи с сервером. Повторяем запрос каждые 2 секунды.");
        }
      } finally { clearTimeout(timeout); }
      timer = window.setTimeout(poll, 2000);
    }
    void poll();
    return () => { closed = true; request?.abort(); clearTimeout(timer); };
  }, [refresh]);
  return { data, error, setData };
}

function Badge({ run }: { run: Entry }) {
  return <span className={"badge " + run.status}>{states[run.status]}</span>;
}

export function History({ open }: { open: (id: string) => void }) {
  const { data, error } = usePolling(
    async signal => (await get<{ items: Entry[] }>("", signal)).items,
    entries => entries.some(active),
  );
  return <div className="reports">
    <div className="heading"><div><h1>История запусков</h1>
      <p>Разборы текущей сессии</p></div></div>
    {error && <div role="alert" className="import-error">{error}</div>}
    {!data && !error && <p role="status">Загружаем историю…</p>}
    {data && (data.length === 0 ?
      <div className="message">Здесь появятся запуски после подтверждения файла в разделе «Импорт отзывов».</div> :
      <div className="panel history">{data.map(run =>
        <button key={run.run_id} onClick={() => open(run.run_id)}>
          <b>Переводы по номеру телефона{run.mode === "live" && " · Live"}</b>
          <span><small>Дата запуска</small>{created(run)}</span>
          <span><small>Период отзывов</small>{period(run)}</span>
          <span><small>Разобрано</small>{run.coverage.total_count} из {run.eligible_count}</span>
          <span><small>Статус</small><Badge run={run}/></span>
          <Glyph name="arrow"/>
        </button>)}</div>)}
  </div>;
}

function Highlight({ row, selected }: { row: Review; selected: string }) {
  const value = row.original_text;
  if (!value?.trim()) return <em>Пустое поле</em>;
  const points = Array.from(value);
  const links = row.problems.filter(p => !selected || p.issue_id === selected);
  const limits = [...new Set([0, ...links.flatMap(p => [p.start, p.end]), points.length])].sort((a,b) => a-b);
  return <>{limits.slice(1).map((end,i) => {
    const start = limits[i];
    const part = points.slice(start,end).join("");
    return links.some(p => p.start <= start && p.end >= end) ? <mark key={start}>{part}</mark> : part;
  })}</>;
}

const failures: Record<string,string> = {
  configuration_unavailable: "Настройки обработки недоступны", invalid_output: "Ошибка результата",
  payment_required: "Проверьте баланс Mozg AI", usage_unknown: "Расход неизвестен, требуется сверка",
  rate_limited: "Ограничение частоты запросов", provider_error: "Ошибка провайдера",
  lease_expired: "Истёк срок обработки", run_budget: "Лимит запуска", daily_budget: "Дневной лимит",
};

function Source({ row, issues, selected, edit }: {
  row: Review; issues: Issue[]; selected: string; edit?: () => void;
}) {
  const primary = row.problems.find(p => p.issue_id === selected);
  const links = primary ? [primary, ...row.problems.filter(p => p !== primary)] : row.problems;
  const action = row.classified ? "Проверить и исправить" : "Разметить вручную";
  return <div className="source-row" data-row={row.source_row}>
    <span className="row-number">Строка № {row.source_row}</span>
    {primary && <small data-source={primary.source}>{origins[primary.source]}</small>}
    {edit && !row.exclusion_reason && <button className="edit-action" onClick={edit}
      aria-label={action + " · строка № " + row.source_row}>
      {action} <Glyph name="arrow"/>
    </button>}
    <div className="source-content">
      <p><Highlight row={row} selected={selected}/></p>
      <div className="assignments">
        {links.map(p => <div key={p.issue_id} className="assignment">
          {p === primary ? <strong>Цитата</strong> : <>
            <strong>{primary && "Также · "}{issues.find(i => i.issue_id === p.issue_id)?.title}</strong>
            <small data-source={p.source}>{origins[p.source]}</small>
          </>}
          <span>«{p.quote}»</span>
        </div>)}
        {row.reason && <span className={row.needs_review ? "review-flag" : "neutral"}>
          {row.needs_review && <strong>На проверку · </strong>}{reasonLabel(row)}
        </span>}
        {row.status !== "succeeded" && <span className="excluded">{statuses[row.status]}
          {row.error_type && " · " + (failures[row.error_type] ?? "Сбой автоматического этапа")}
          {row.status === "invalid" && (row.exclusion_reason === "non_text" ? " · Не текст" : " · Пустая строка")}</span>}
        {row.manual_at && <span className="manual">Ручное решение</span>}
        {row.duplicate_row && <span className="neutral">Копия строки {row.duplicate_row}</span>}
      </div>
    </div>
  </div>;
}

const pct = (n: number) => n.toLocaleString("ru-RU") + "\u00a0%";

function QualityNote({ close, mode }: { close: () => void; mode: Entry["mode"] }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  return (
    <dialog className="editor quality" ref={dialog} aria-labelledby="quality-title" onClose={close}>
      <div className="edit-head">
        <h2 id="quality-title">Контрольный эксперимент 7B</h2>
        <button aria-label="Закрыть" onClick={() => dialog.current?.close()}>×</button>
      </div>
      <div className="edit-body">
        <p>{mode === "live" ? <strong>Этот разбор использует Mozg AI.</strong> :
          <><strong>В демо работают правила.</strong> Отзывы не отправляются модели.</>} Покрытие показывает,
          для какой части пригодных строк есть решение.</p>
        <h3>Отдельная проверка модели</h3>
        <p>В эксперименте через Mozg AI модель openai/gpt-6-luna классифицировала 80 уникальных
          синтетических отзывов. Результаты сравнили с утверждённой эталонной разметкой.</p>
        <dl>
          <dt>Верные назначения (TP)</dt><dd>69</dd>
          <dt>Лишние (FP)</dt><dd>0</dd>
          <dt>Пропущенные (FN)</dt><dd>3</dd>
          <dt>Micro-Precision</dt><dd>100&nbsp;%</dd>
          <dt>Micro-Recall</dt><dd>95,83&nbsp;%</dd>
          <dt>Micro-F1</dt><dd>97,87&nbsp;%</dd>
          <dt>Strict Exact Match</dt><dd>93,75&nbsp;%</dd>
          <dt>Цитаты, одобренные владельцем</dt><dd>69/69</dd>
        </dl>
        <p>Для строгого совпадения должны совпасть все проблемы и причина отсутствия назначения, если она указана.
          Эти результаты относятся только к контрольной выборке. Качество на реальных банковских
          данных и экономию времени не измеряли.</p>
      </div>
    </dialog>
  );
}

function CardPreview({ run, group, open }: {
  run: Run; group: Run["groups"][number]; open: () => void;
}) {
  const { data: card, error } = usePolling(
    signal => get<Card>("/" + run.run_id + "/cards/" + group.issue_id, signal), () => false, run.revision,
  );
  const stale = card && card.revision !== run.revision;
  const selected = card?.evidence.filter(e => card.selected_review_ids.includes(e.review_id));
  return <>
    <h2>Карточка проблемы</h2>
    <p className="card-state">{group.card_state === "verified" ? "Подтверждена" : "Черновик"} · Версия {run.revision}</p>
    {error ? <p role="alert">{error}</p> : !card ? <p role="status">Загружаем карточку…</p> :
      stale ? <p role="status">Данные изменились. Откройте карточку для сверки.</p> : <>
        <div className="card-facts">
          <h3>Выбрано цитат · {selected?.length} из {card.evidence.length}</h3>
          {selected?.length ? <ul>{selected.map(e =>
            <li key={e.review_id}>№ {e.source_row} · «{e.quote}»</li>)}</ul> :
            <p>Сверьте фрагменты с оригиналами и выберите цитаты в карточке.</p>}
          <h3>Наблюдение</h3>
          <p>{card.observation.replace(/(\d) %/g, "$1\u00a0%")}</p>
        </div>
        <div className="proposal">
          <h3>Гипотеза <small>Ещё не проверена</small></h3>
          <p>{card.hypothesis || "Не заполнена"}</p>
          <h3>Вопрос для исследования</h3>
          <p>{card.question || "Не заполнен"}</p>
        </div>
      </>}
    <button className="primary open-card" disabled={error === limitMessage} onClick={open}>
      Открыть карточку
    </button>
  </>;
}

export function RunScreen({ id, back }: { id: string; back: () => void }) {
  const [filter, setFilter] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [quality, setQuality] = useState(false);
  const sources = useRef<HTMLElement>(null);
  function showGroup(key: string) {
    setFilter(key);
    setNotice("");
    requestAnimationFrame(() => {
      const area = sources.current;
      if (!area) return;
      area.focus({ preventScroll: true });
      if (window.matchMedia("(max-width: 760px)").matches || area.getBoundingClientRect().top < 0)
        area.scrollIntoView({ block: "start" });
    });
  }
  const [editing, setEditing] = useState<{ row: Review; version: number }>();
  const [cardId, setCardId] = useState("");
  const desk = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    // Keep the page behind the dialog stable while a new preview revision loads.
    const pane = desk.current;
    if (!cardId || !pane || !window.matchMedia("(max-width: 760px)").matches) return;
    pane.style.minHeight = pane.offsetHeight + "px";
    return () => { pane.style.removeProperty("min-height"); };
  }, [cardId]);
  const [notice, setNotice] = useState("");
  const [refresh, setRefresh] = useState(0);
  const floor = useRef(0);
  function reload(revision: number) {
    floor.current = Math.max(floor.current, revision);
    setRefresh(n => n + 1);
  }
  const { data, error, setData } = usePolling<Report>(async signal => {
    const run = await get<Run>("/" + id, signal);
    if (run.run_id !== id || run.revision < floor.current) throw new StaleResponse();
    // Let both requests settle before scheduling a retry, respecting the longer 429.
    const [rowResult, editResult] = await Promise.allSettled([
      get<{ items: Review[]; revision: number }>("/" + id + "/reviews", signal),
      active(run) ? undefined : get<{ items: Edit[]; revision: number }>("/" + id + "/edits", signal),
    ]);
    if (signal.aborted) throw new StaleResponse();
    if (rowResult.status === "rejected") throw rowResult.reason;
    if (editResult.status === "rejected") throw editResult.reason;
    const rows = rowResult.value;
    const edits = editResult.value;
    floor.current = Math.max(floor.current, run.revision, rows.revision, edits?.revision ?? 0);
    if (run.revision !== floor.current || rows.revision !== run.revision ||
      (edits && edits.revision !== run.revision)) throw new StaleResponse();
    return { run, rows: rows.items, edits: edits?.items };
  }, report => active(report.run), refresh);
  const run = data?.run;
  const rows = data?.rows;
  const current = rows?.find(r => r.id === editing?.row.id);
  const selected = run?.groups.find(g => g.issue_id === filter);
  function saved(value: Result) {
    if (!data || value.revision < floor.current || value.summary.run_id !== id) {
      reload(floor.current);
      return;
    }
    const names = value.summary.issues.filter(i => value.affected_issue_ids.includes(i.issue_id)).map(i => i.title);
    const changed = value.revision !== data.run.revision;
    setNotice("Строка № " + value.review.source_row + (changed ?
      (names.length ? ". Обновлены группы «" + names.join("», «") + "»." : ". Решение сохранено.") :
      ". Изменений нет.") + (value.affected_cards.length ? " Проверьте обновлённые черновики карточек." : ""));
    if (selected && !value.summary.groups.some(g => g.issue_id === filter)) setFilter("");
    setData({ run: value.summary, rows: data.rows.map(r => r.id === value.review.id ? value.review : r) });
    setEditing(undefined);
    reload(value.revision);
  }
  const excluded = run && run.excluded_counts.invalid + run.excluded_counts.excluded_duplicate;
  const duplicates = rows?.filter(row => row.duplicate_row != null).length;
  const empty = rows?.filter(row => row.exclusion_reason === "empty").length;
  const nonText = rows?.filter(row => row.exclusion_reason === "non_text").length;
  const filters = [
    { key: "", label: "Все строки", count: rows?.length },
    { key: "check", label: "На проверку", count: run?.needs_review_count },
    { key: "missing", label: "Без решения", count: run?.coverage.remaining_count },
    { key: "excluded", label: "Исключённые", count: excluded },
  ];
  const visible = rows?.filter(row => !filter || (filter === "check" ? row.needs_review :
    filter === "missing" ? !row.classified && !row.exclusion_reason :
    filter === "excluded" ? !!row.exclusion_reason : row.problems.some(p => p.issue_id === filter)));
  return <div className="reports workbench">
    <div className="passport">
      <div className="run-title">
        <button className="back" onClick={back} aria-label="История запусков" title="История запусков">
          <Glyph name="arrow"/>
        </button>
        {run && <><h1>Переводы по номеру телефона</h1><Badge run={run}/><span>{period(run)}</span></>}
      </div>
      {error && <div role="alert" className="import-error">{error}</div>}
      {!run && !error && <p role="status">Загружаем разбор…</p>}
      {run && <section className="overview" data-expanded={expanded} data-revision={run.revision} aria-label="Сведения о разборе">
        <div className="totals">
          <div><span>Строк <b>{rows?.length}</b></span><span>Пригодно <b>{run.eligible_count}</b></span>
            <span>Пустых <b>{empty}</b></span>
            {!!nonText && <span>Нетекстовых <b>{nonText}</b></span>}
          </div>
          <div><span>Дубликатов <b>{duplicates}</b></span>
            <span>{run.duplicate_policy === "first_only" ? "Исключено копий" : "Учтено копий"} <b>{
              run.duplicate_policy === "first_only" ? run.excluded_counts.excluded_duplicate : duplicates}</b></span>
          </div>
        </div>
        <div className="coverage" aria-live="polite">
          <div className="completion">
            <b>Покрытие</b>
            <strong>{run.coverage.total_count} из {run.eligible_count} · {pct(run.coverage.total_pct)}</strong>
            <progress aria-label="Покрытие" max={run.eligible_count} value={run.coverage.total_count}/>
            {active(run) ? <span>Разбор продолжится после закрытия вкладки.</span> :
              <button className="quality-link" aria-haspopup="dialog" onClick={() => setQuality(true)}>
                Точность оценивается отдельно
              </button>}
          </div>
          <div className="breakdown" id="coverage-details">
            <span>Автоматически <b>{run.coverage.machine_count} из {run.eligible_count} · {pct(run.coverage.machine_pct)}</b></span>
            <span>Вручную <b>{run.coverage.manual_count}</b></span>
            <span>Исправленные отзывы учтены один раз.</span>
          </div>
        </div>
        <div className="filters" role="group" aria-label="Отбор исходных строк">
          {filters.map(f => <button key={f.key} aria-label={f.label} aria-pressed={filter === f.key}
            aria-describedby={"count-" + f.key} onClick={() => showGroup(f.key)}>
            {f.label} <b id={"count-" + f.key}>{f.count}</b>
          </button>)}
        </div>
      </section>}
      {run && <button className="passport-toggle" aria-controls="coverage-details" aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}>{expanded ? "Свернуть" : "Подробнее"}</button>}
      {data?.edits && <EditLog edits={data.edits} issues={data.run.issues} />}
    </div>
    {run && <>
      {quality && <QualityNote mode={run.mode} close={() => setQuality(false)}/>}
      {run.mode === "live" && run.budget && <p role="status">Live · Mozg AI · Вызовы за запуск с учётом повторов
        {" "}{run.budget.used_calls} из {run.budget.call_limit} · В резерве {run.budget.reserved_calls}
        {" "}· Подтверждено токенов {run.budget.confirmed_tokens}
        {run.budget.on_hold && " · Новые запросы заблокированы до сверки."}</p>}
      {run.stop_reason && <p className="hint" role="alert">
        {failures[run.stop_reason] ?? "Часть данных не удалось обработать"}. Сохранённые результаты доступны ниже.</p>}
      {editing && current && <ReviewEditor initial={editing.row} current={current}
        version={editing.version} run={run} cancel={() => setEditing(undefined)} saved={saved} reload={reload} syncError={error} />}
      {cardId && <ResearchCard run={run} issueId={cardId} close={() => setCardId("")} reload={reload}/>}
      <div className="result-layout">
        <section className="groups" aria-labelledby="groups-title">
          <h2 id="groups-title" tabIndex={-1}>Группы проблем <span>{run.groups.length}</span></h2>
          {run.groups.length === 0 && <p className="zero">{active(run) ? "Ожидаем результаты…" :
            run.coverage.total_count === 0 ? "Нет успешных результатов." : "В текущей разметке нет назначенных проблем."}</p>}
          {run.groups.map(group => <button key={group.issue_id} aria-pressed={filter === group.issue_id}
            onClick={() => showGroup(filter === group.issue_id ? "" : group.issue_id)}>
            <small>{group.category}{group.card_state === "verified" && " · Карточка подтверждена"}</small>
            <span>{pct(group.share_pct)}</span>
            <b>{group.title}</b><strong>{group.count}</strong>
          </button>)}
          <p className="denominator">Доли от {run.eligible_count} пригодных отзывов. Один отзыв может входить в несколько групп.
            Сумма долей может превышать 100&nbsp;%. Частота не задаёт приоритет.</p>
        </section>
        <section className="sources" ref={sources} tabIndex={-1} aria-labelledby="source-title">
          <a className="jump" href="#groups-title">↑ К группам</a>
          <h2 id="source-title">{selected?.title ?? (filter ? filters.find(f => f.key === filter)?.label : "Исходные отзывы")}
            {!selected && <span>{visible?.length}</span>}</h2>
          {filter === "missing" && <p className="definition">
            Пригодные строки без автоматического или ручного решения. «Без жалобы» и «На проверку»
            уже получили решение. Исключённые строки сюда не входят.
          </p>}
          {selected && <>
            <p className="definition">{selected.definition}</p>
            <div className="source-summary"><b>Исходные отзывы</b>
              <strong>{selected.count} из {run.eligible_count} · {pct(selected.share_pct)}</strong></div>
          </>}
          {filter && <div className="return-links">
            <button onClick={() => showGroup("")}>Все строки</button>
            {selected && !active(run) && <a href="#desk">К карточке ↓</a>}
          </div>}
          {notice && <p className="change-notice" role="status">{notice}</p>}
          {!visible ? <p role="status">Обновляем строки…</p> :
            visible.length === 0 ? <p className="zero">Нет отзывов по этому фильтру.</p> :
              visible.map(row => <Source key={row.id} row={row} issues={run.issues}
                selected={selected?.issue_id ?? ""} edit={active(run) ? undefined : () => {
                  setNotice(""); setEditing({ row, version: run.revision });
                }}/>)}
        </section>
        <section className="desk" id="desk" ref={desk} tabIndex={-1} aria-label="Рабочая область">
          {selected && !active(run) ?
            <CardPreview key={selected.issue_id} run={run} group={selected}
              open={() => { setNotice(""); setCardId(selected.issue_id); }}/> :
            <>
              <h2>Проверка разметки</h2>
              {active(run) ? <p role="status">Проверить назначения и открыть карточку можно после окончания разбора.</p> :
                <>
                  {run.needs_review_count > 0 && <div className="queue-note">
                    <h3>На проверку <span>{run.needs_review_count}</span></h3>
                    <p>Неоднозначные жалобы или проблемы вне справочника.</p>
                    <button className="link" onClick={() => showGroup("check")}>Показать отзывы</button>
                  </div>}
                  <h3>Как читать выделение</h3>
                  <p><mark>Маркер</mark> показывает границы цитаты. Проверьте, подтверждает ли она назначенную проблему.</p>
                  <div className="legend">
                    <small data-source={run.mode}>{origins[run.mode]}</small>
                    <small data-source="manual">Вручную</small>
                  </div>
                  <h3>Карточка проблемы</h3>
                  <p>{run.groups.length ? "Выберите группу, чтобы изучить доказательства и подготовить карточку." :
                    "Для карточки нужна группа. Проверьте назначения в исходных отзывах."}</p>
                  <a className="jump" href="#groups-title">К группам</a>
                </>}
            </>}
        </section>
      </div>
      <footer className="work-note">Числа рассчитаны программно. {run.mode === "demo" ?
        "Автоматические назначения получены по правилам демо." : "Автоматические назначения предложены моделью."}</footer>
    </>}
  </div>;
}
