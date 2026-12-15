import { useEffect, useRef, useState } from "react";
import { Glyph } from "./ImportScreen";

const states = {
  queued: "В очереди", running: "Обработка", completed: "Завершён",
  partial: "Частично завершён", failed: "Ошибка обработки",
};
type Entry = {
  run_id: string; created_at: string; period_from: string; period_to: string;
  status: keyof typeof states; eligible_count: number; revision: number; mode: "demo";
  coverage: { machine_count: number; remaining_count: number };
  counts: { pending: number; processing: number; failed: number; budget_exceeded: number };
  duplicate_policy: "first_only" | "keep_all";
  stop_reason: string | null;
};
type Issue = { issue_id: string; title: string; category: string; definition: string };
type Run = Entry & {
  groups: (Issue & { count: number; share_pct: number })[];
  issues: Issue[]; needs_review_count: number;
  excluded_counts: { invalid: number; excluded_duplicate: number };
};
const reasons = { no_complaint: "Без жалобы", ambiguous: "Неоднозначно", outside_taxonomy: "Вне справочника" };
const statuses = {
  pending: "Ожидает", processing: "В обработке", failed: "Ошибка обработки",
  budget_exceeded: "Исчерпан бюджет", excluded_duplicate: "Исключён дубликат", invalid: "Исключено",
};
type Review = {
  id: string; source_row: number; original_text: string | null; duplicate_row: number | null;
  reason: keyof typeof reasons | null; needs_review: boolean; exclusion_reason: string | null;
  status: keyof typeof statuses | "succeeded";
  problems: { issue_id: string; quote: string }[];
};
type Report = { run: Run; rows?: Review[] };
const active = (r: Entry) => r.status === "queued" || r.status === "running";
const date = (d: string) => d.split("-").reverse().join(".");
const period = (r: Entry) => date(r.period_from) + " – " + date(r.period_to);
const created = (r: Entry) => new Date(r.created_at).toLocaleString("ru-RU", {
  day: "numeric", month: "long", hour: "2-digit", minute: "2-digit",
});

class AccessError extends Error {}

async function get<T,>(url: string, signal: AbortSignal): Promise<T> {
  const response = await fetch("/api/v1/runs" + url, { signal, cache: "no-store" });
  if (response.status === 401) throw new AccessError("Сессия истекла. Обновите страницу для нового импорта.");
  if (response.status === 404) throw new AccessError("Запуск недоступен в этой сессии.");
  if (!response.ok) throw Error();
  return response.json();
}

// One outstanding poll per screen. Never merge rows and summary from different revisions.
function usePolling<T>(read: (signal: AbortSignal) => Promise<T>, more: (data: T) => boolean) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  useEffect(() => {
    let closed = false;
    let timer: number;
    let request: AbortController;
    async function poll() {
      request = new AbortController();
      const timeout = window.setTimeout(() => request.abort(), 10000);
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
        setError("Нет связи с сервером. Повторяем запрос каждые 2 секунды.");
      } finally { clearTimeout(timeout); }
      timer = window.setTimeout(poll, 2000);
    }
    void poll();
    return () => { closed = true; request.abort(); clearTimeout(timer); };
  }, []);
  return { data, error };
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
      <p>Разборы текущей сессии · Демо-режим</p></div></div>
    {error && <div role="alert" className="import-error">{error}</div>}
    {!data && !error && <p role="status">Загружаем историю…</p>}
    {data && (data.length === 0 ?
      <div className="message">Здесь появятся запуски после подтверждения файла в разделе «Импорт отзывов».</div> :
      <div className="panel history">{data.map(run =>
        <button key={run.run_id} onClick={() => open(run.run_id)}>
          <span><small>{created(run)}</small><b>Переводы по номеру телефона</b></span>
          <span><small>Период отзывов</small>{period(run)}</span>
          <span><small>Разобрано</small>{run.coverage.machine_count} из {run.eligible_count}</span>
          <Badge run={run}/><Glyph name="arrow"/>
        </button>)}</div>)}
  </div>;
}

function Source({ row, issues }: { row: Review; issues: Issue[] }) {
  return <div className="source-row">
    <span className="row-number">№ {row.source_row}</span>
    <div>
      <p>{row.original_text?.trim() ? row.original_text : <em>Пустое поле</em>}</p>
      <div className="assignments">
        {row.problems.map(p => <div key={p.issue_id} className="assignment">
          <strong>{issues.find(i => i.issue_id === p.issue_id)?.title}</strong>
          <span>«{p.quote}»</span>
        </div>)}
        {row.reason && <span className={row.needs_review ? "excluded" : "neutral"}>{reasons[row.reason]}</span>}
        {row.status !== "succeeded" && <span className="excluded">{statuses[row.status]}
          {row.status === "invalid" && (row.exclusion_reason === "non_text" ? " · Не текст" : " · Пустая строка")}</span>}
        {row.duplicate_row && <span className="neutral">Копия строки {row.duplicate_row}</span>}
      </div>
    </div>
  </div>;
}

export function RunScreen({ id, back }: { id: string; back: () => void }) {
  const [filter, setFilter] = useState("");
  const sources = useRef<HTMLElement>(null);
  function showGroup(key: string) {
    setFilter(filter === key ? "" : key);
    if (window.matchMedia("(max-width: 900px)").matches) {
      requestAnimationFrame(() => sources.current?.scrollIntoView({ block: "start" }));
    }
  }
  const { data, error } = usePolling<Report>(async signal => {
    const run = await get<Run>("/" + id, signal);
    const rows = await get<{ items: Review[]; revision: number }>("/" + id + "/reviews", signal);
    return { run, rows: rows.revision === run.revision ? rows.items : undefined };
  }, report => active(report.run) || !report.rows);
  const run = data?.run;
  const rows = data?.rows;
  const selected = run?.groups.find(g => g.issue_id === filter);
  const visible = rows?.filter(row => !filter || (filter === "check" ? row.needs_review :
    filter === "excluded" ? !!row.exclusion_reason : row.problems.some(p => p.issue_id === filter)));
  return <div className="reports">
    <button className="link back" onClick={back}>← История запусков</button>
    {error && <div role="alert" className="import-error">{error}</div>}
    {!run && !error && <p role="status">Загружаем разбор…</p>}
    {run && <>
      <div className="heading">
        <div><h1>Переводы по номеру телефона</h1><p>{period(run)} · {run.duplicate_policy === "first_only"
          ? "Только первые совпадения" : "С учётом копий"}</p></div>
        <Badge run={run}/>
      </div>
      <section className="panel overview" aria-live="polite">
        <div className="completion">
          <div><b>Разобрано {run.coverage.machine_count} из {run.eligible_count}</b>
            <span>{active(run) ? "Можно закрыть вкладку. Разбор продолжится на сервере." :
              run.coverage.remaining_count ? "Без результата · " + run.coverage.remaining_count :
              "Все пригодные отзывы обработаны демо-правилами."}</span></div>
          <progress aria-label="Ход обработки" max={run.eligible_count}
            value={run.eligible_count - run.counts.pending - run.counts.processing}/>
        </div>
        <div><small>Групп проблем</small><b>{run.groups.length}</b></div>
        <div><small>Требуют проверки</small><b>{run.needs_review_count}</b></div>
        <div><small>Исключено</small><b>{run.excluded_counts.invalid + run.excluded_counts.excluded_duplicate}</b></div>
      </section>
      {run.stop_reason && <p className="hint" role="alert">{run.stop_reason === "configuration_unavailable" ?
        "Исходная версия правил недоступна." : "Часть данных не удалось обработать."} Сохранённые результаты доступны ниже.</p>}
      <div className="result-layout">
        <section className="panel groups">
          <h2 id="groups-title">Группы проблем</h2>
          <p>Доли рассчитаны от {run.eligible_count} пригодных отзывов. Один отзыв может входить в несколько групп, поэтому сумма долей может превышать 100 %.</p>
          {run.groups.length === 0 && <p className="zero">{active(run) ? "Ожидаем результаты…" :
            run.status === "failed" ? "Нет успешных результатов." : "Демо-правила не нашли совпадений со справочником."}</p>}
          {run.groups.map(group => <button key={group.issue_id} aria-pressed={filter === group.issue_id}
            onClick={() => showGroup(group.issue_id)}>
            <small>{group.category}</small>
            <span><b>{group.title}</b><strong>{group.count}</strong></span>
            <span className="bar-line"><span><i style={{width: group.share_pct + "%"}}/></span>
              {group.share_pct.toLocaleString("ru-RU")} %</span>
          </button>)}
        </section>
        <section className="panel sources" ref={sources}>
          <h2>{selected?.title ?? "Исходные отзывы"} {visible && <span>{visible.length}</span>}</h2>
          {selected && <p>{selected.definition}</p>}
          <div className="filters">
            {[["","Все строки"],["check","На проверку"],["excluded","Исключённые"]].map(([value,label]) =>
              <button key={value} aria-pressed={filter === value} onClick={() => setFilter(value)}>{label}</button>)}
          </div>
          <a className="jump" href="#groups-title">↑ К группам</a>
          {!visible ? <p role="status">Обновляем строки…</p> :
            visible.length === 0 ? <p className="zero">Нет отзывов по этому фильтру.</p> :
              visible.map(row => <Source key={row.id} row={row} issues={run.issues}/>)}
        </section>
      </div>
    </>}
  </div>;
}
