import { useEffect, useRef, useState } from "react";
import { EditLog, ReviewEditor, reasonLabel, sources as origins } from "./ReviewEditor";
import type { Decision, Edit, Result } from "./ReviewEditor";
import "./edits.css";
import { ResearchCard } from "./ResearchCard";
import { Glyph } from "./ImportScreen";

const states = {
  queued: "В очереди", running: "Обработка", completed: "Завершён",
  partial: "Частично завершён", failed: "Ошибка обработки",
};
type Entry = {
  run_id: string; created_at: string; period_from: string; period_to: string;
  status: keyof typeof states; eligible_count: number; revision: number; mode: "demo";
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
      <p>Разборы текущей сессии · Демо-режим</p></div></div>
    {error && <div role="alert" className="import-error">{error}</div>}
    {!data && !error && <p role="status">Загружаем историю…</p>}
    {data && (data.length === 0 ?
      <div className="message">Здесь появятся запуски после подтверждения файла в разделе «Импорт отзывов».</div> :
      <div className="panel history">{data.map(run =>
        <button key={run.run_id} onClick={() => open(run.run_id)}>
          <b>Переводы по номеру телефона</b>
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
  configuration_unavailable: "Недоступны правила", invalid_output: "Ошибка результата",
  lease_expired: "Истёк срок обработки", run_budget: "Лимит запуска", daily_budget: "Дневной лимит",
};

function Source({ row, issues, selected, edit }: {
  row: Review; issues: Issue[]; selected: string; edit?: () => void;
}) {
  const action = row.classified ? "Проверить и исправить" : "Разметить вручную";
  return <div className="source-row" data-row={row.source_row}>
    <span className="row-number">№ {row.source_row}</span>
    {edit && !row.exclusion_reason && <button className="edit-action" onClick={edit}
      aria-label={action + " · строка № " + row.source_row}>
      {action} <Glyph name="arrow"/>
    </button>}
    <div className="source-content">
      <p><Highlight row={row} selected={selected}/></p>
      <div className="assignments">
        {row.problems.map(p => <div key={p.issue_id} className="assignment">
          <strong>{issues.find(i => i.issue_id === p.issue_id)?.title}</strong>
          <small data-source={p.source}>{origins[p.source]}</small>
          <span>«{p.quote}»</span>
        </div>)}
        {row.reason && <span className={row.needs_review ? "excluded" : "neutral"}>{reasonLabel(row)}</span>}
        {row.status !== "succeeded" && <span className="excluded">{statuses[row.status]}
          {row.error_type && " · " + (failures[row.error_type] ?? "Сбой автоматического этапа")}
          {row.status === "invalid" && (row.exclusion_reason === "non_text" ? " · Не текст" : " · Пустая строка")}</span>}
        {row.manual_at && <span className="manual">Ручное решение</span>}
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
  const [editing, setEditing] = useState<{ row: Review; version: number }>();
  const [cardId, setCardId] = useState("");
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
  const visible = rows?.filter(row => !filter || (filter === "check" ? row.needs_review :
    filter === "missing" ? !row.classified && !row.exclusion_reason :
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
      <section className="panel overview" data-revision={run.revision} aria-live="polite">
        <div className="completion">
          <div className="coverage-title">
            <h2>Покрытие</h2>
            <b>{run.coverage.total_pct.toLocaleString("ru-RU")}&nbsp;%</b>
          </div>
          <progress aria-label="Покрытие" max={run.eligible_count} value={run.coverage.total_count}/>
          <strong>Разобрано {run.coverage.total_count} из {run.eligible_count}</strong>
          <span>{active(run) ? "Можно закрыть вкладку. Разбор продолжится на сервере." :
            "Покрытие показывает полноту разбора. Точность оценивается отдельно."}</span>
        </div>
        <div><small>Групп проблем</small><b>{run.groups.length}</b></div>
        <div><small>Требуют проверки</small><b>{run.needs_review_count}</b></div>
        <div><small>Исключено</small><b>{run.excluded_counts.invalid + run.excluded_counts.excluded_duplicate}</b></div>
        <div className="breakdown">
          <span>Автоматически <b>{run.coverage.machine_count} из {run.eligible_count} · {run.coverage.machine_pct.toLocaleString("ru-RU")}&nbsp;%</b></span>
          <span>Вручную <b>{run.coverage.manual_count}</b></span>
          <span>Без решения <b>{run.coverage.remaining_count}</b></span>
          <span>Исправленные отзывы учитываются в общем итоге один раз.</span>
        </div>
      </section>
      {data?.edits && <EditLog edits={data.edits} issues={run.issues} />}
      {run.stop_reason && <p className="hint" role="alert">{run.stop_reason === "configuration_unavailable" ?
        "Исходная версия правил недоступна." : "Часть данных не удалось обработать."} Сохранённые результаты доступны ниже.</p>}
      {editing && current && <ReviewEditor initial={editing.row} current={current}
        version={editing.version} run={run} cancel={() => setEditing(undefined)} saved={saved} reload={reload} syncError={error} />}
      {cardId && <ResearchCard run={run} issueId={cardId} close={() => setCardId("")} reload={reload}/>}
      <div className="result-layout">
        <section className="panel groups">
          <h2 id="groups-title">Группы проблем</h2>
          <p>Доли рассчитаны от {run.eligible_count} пригодных отзывов. Один отзыв может входить в несколько групп, поэтому сумма долей может превышать 100&nbsp;%.</p>
          {run.groups.length === 0 && <p className="zero">{active(run) ? "Ожидаем результаты…" :
            run.coverage.total_count === 0 ? "Нет успешных результатов." : "В текущей разметке нет назначенных проблем."}</p>}
          {run.groups.map(group => <button key={group.issue_id} aria-pressed={filter === group.issue_id}
            onClick={() => showGroup(group.issue_id)}>
            <small>{group.category}{group.card_state === "verified" && " · Подтверждена"}</small>
            <span><b>{group.title}</b><strong>{group.count}</strong></span>
            <span className="bar-line"><span><i style={{width: group.share_pct + "%"}}/></span>
              {group.share_pct.toLocaleString("ru-RU")}&nbsp;%</span>
          </button>)}
        </section>
        <section className="panel sources" ref={sources}>
          <h2>{selected?.title ?? "Исходные отзывы"} {visible && <span>{visible.length}</span>}</h2>
          {selected && <p>{selected.definition}</p>}
          {selected && !active(run) && <button className="open-card" onClick={() => {
            setNotice(""); setCardId(selected.issue_id);
          }}>Карточка проблемы · {selected.card_state === "verified" ? "Подтверждена" : "Черновик"} →</button>}
          <div className="filters">
            {[["","Все строки"],["check","На проверку"],["missing","Без решения"],["excluded","Исключённые"]].map(([value,label]) =>
              <button key={value} aria-pressed={filter === value} onClick={() => setFilter(value)}>{label}</button>)}
          </div>
          <a className="jump" href="#groups-title">↑ К группам</a>
          {notice && <p className="change-notice" role="status">{notice}</p>}
          {!visible ? <p role="status">Обновляем строки…</p> :
            visible.length === 0 ? <p className="zero">Нет отзывов по этому фильтру.</p> :
              visible.map(row => <Source key={row.id} row={row} issues={run.issues}
                selected={selected?.issue_id ?? ""} edit={active(run) ? undefined : () => {
                  setNotice(""); setEditing({ row, version: run.revision });
                }}/>)}
        </section>
      </div>
    </>}
  </div>;
}
