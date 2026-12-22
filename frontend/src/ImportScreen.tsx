import { useEffect, useRef, useState } from "react";

const paths = {
  upload: "M12 16V3m-5 5 5-5 5 5M4 14v5a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5",
  book: "M12 6Q8 3 2 5v15q5-2 10 0 5-2 10 0V5q-6-2-10 1v14",
  arrow: "M3 12h17m-6-6 6 6-6 6",
  table: "M3 5q0-2 2-2h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2z M3 9h18M3 15h18M10 9v12",
  file: "M5 2h9l5 5v15H5z M14 2v6h5 M9 12h6M9 16h6",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
  shield: "m12 2 8 3v6q0 7-8 11-8-4-8-11V5z M8.5 12l2.5 2.5 5-5",
  check: "m4 12 5 5L20 6",
  close: "M6 6l12 12M6 18 18 6",
};

export function Glyph({ name }: { name: keyof typeof paths }) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

function Sheets() {
  return <svg className="sheets" viewBox="0 0 148 92" fill="none" aria-hidden="true">
    <g transform="rotate(-13 55 42)">
      <rect x="26" y="12" width="57" height="66" rx="8" fill="var(--accent-soft)" stroke="var(--accent)"/>
      <path d="M37 27h35m-35 9h35m-35 9h20" stroke="var(--accent)" strokeWidth="3" strokeLinecap="round"/>
    </g>
    <g transform="rotate(8 85 45)">
      <path d="M64 6h35l16 16v51a8 8 0 0 1-8 8H64a8 8 0 0 1-8-8V14a8 8 0 0 1 8-8" fill="white" stroke="var(--accent)" strokeWidth="1.6"/>
      <path d="M99 6v11q0 5 5 5h11" fill="var(--accent-soft)" stroke="var(--accent)" strokeWidth="1.6"/>
      <rect x="67" y="31" width="36" height="33" rx="3" fill="var(--accent-soft)"/>
      <path d="M67 39h36v-5q0-3-3-3H70q-3 0-3 3z" fill="var(--accent)"/>
      <path d="M79 39v25m12-25v25M67 47h36m-36 8h36" stroke="#fff" strokeWidth="2"/>
    </g>
    <circle cx="111" cy="68" r="18" fill="var(--accent)" stroke="var(--surface)" strokeWidth="3"/>
    <path d="M111 75V61m-6 6 6-6 6 6" stroke="white" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"/>
    <path d="m18 13 1.5 5L25 20l-5.5 2-1.5 5-2-5-5-2 5-2zM131 32l1 4 4 1-4 1-1 4-1-4-4-1 4-1z" fill="var(--evidence)"/>
  </svg>;
}

type Row = { source_row: number; original_text: string | null; duplicate_of: number | null;
  exclusion_reason: "empty" | "non_text" | "excluded_duplicate" | null };
type Preview = { columns: string[]; delimiter: string | null; sheet: string | null;
  warnings: string[]; row_count: number; eligible_count: number; excluded_count: number;
  duplicate_count: number; fingerprint: string | null; rows: Row[]; can_confirm: boolean;
  examples: string[][] };
type Step = "headers" | "preview" | "confirm";
type Policy = "first_only" | "keep_all";
const textHeaders = new Set(["отзыв", "отзывы", "текст отзыва", "комментарий", "комментарий клиента",
  "text", "feedback", "review", "comment"]);

function suggestedColumn(columns: string[]) {
  if (columns.length === 1) return columns[0];
  const matches = columns.filter(name => textHeaders.has(name.trim().toLowerCase().replace(/\s+/gu, " ")));
  return matches.length === 1 ? matches[0] : "";
}

const labels = { empty: "Пустая строка", non_text: "Не текст", excluded_duplicate: "Копия" };
const actions = { headers: "Читаем файл…", preview: "Проверяем строки…", confirm: "Сверяем файл…" };

export function ImportScreen({ onStart, mode }: { onStart: (id: string) => void; mode: "demo" | "live" }) {
  const live = mode === "live";
  const requestId = useRef("");
  const input = useRef<HTMLInputElement>(null);
  const target = useRef<HTMLDivElement>(null);
  const parsing = useRef<HTMLDetailsElement>(null);
  const [expires, setExpires] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState<Step>();
  const [file, setFile] = useState<File>();
  const [meta, setMeta] = useState<Preview>();
  const [result, setResult] = useState<Preview>();
  const [column, setColumn] = useState("");
  const [separator, setSeparator] = useState("");
  const [policy, setPolicy] = useState<Policy>("first_only");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [runId, setRunId] = useState("");
  const [consent, setConsent] = useState(false);
  const [drag, setDrag] = useState(false);

  function invalidate() {
    setResult(undefined);
    setRunId("");
    requestId.current = "";
    setConsent(false);
    if (expires) setError("");
  }

  async function session() {
    invalidate();
    setError("");
    setExpires("");
    try {
      const response = await fetch("/api/v1/session", { cache: "no-store" });
      if (!response.ok) throw Error();
      const session = await response.json();
      if (session.mode !== mode) {
        setError("Режим обработки изменился. Обновите страницу.");
        return;
      }
      const when = new Date(session.expires_at);
      setExpires(when.toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }));
    } catch { setError("Сессия недоступна. Проверьте подключение и повторите попытку."); }
  }

  useEffect(() => { void session(); }, []);

  async function submit(step: Step, source = file, delim = separator, nextPolicy = policy) {
    if (!source || busy || !expires) return;
    if (step !== "confirm") invalidate();
    setBusy(step);
    setError("");
    try {
      const body = new FormData();
      body.append("file", source);
      if (delim) body.append("delimiter", delim);
      if (step !== "headers") {
        body.append("column", column);
        body.append("duplicate_policy", nextPolicy);
        body.append("journey", "phone_transfer");
        if (from) body.append("period_from", from);
        if (to) body.append("period_to", to);
      }
      if (step === "confirm" && result?.fingerprint && consent) {
        body.append("fingerprint", result.fingerprint);
        body.append("data_confirmed", "true");
        requestId.current ||= crypto.randomUUID();
        body.append("request_id", requestId.current);
        body.append("expected_mode", mode);
      }
      const response = await fetch(step === "confirm" ? "/api/v1/runs" : "/api/v1/preview", {
        method: "POST", headers: { "X-Product-Insight": "1",
          ...(live && step === "confirm" && consent ? { "X-Confirm-Mozg": "paid" } : {}) }, body,
      });
      const data = await response.json();
      if (!response.ok) {
        if (response.status === 401) setExpires("");
        if ([401, 404, 409].includes(response.status)) invalidate();
        const issue = data.error;
        if (issue.field === "delimiter" && parsing.current) parsing.current.open = true;
        setError((issue.source_row ? "Строка " + issue.source_row + ". " : "") + issue.message);
        return;
      }
      if (step === "headers") {
        setMeta(data);
        setColumn(suggestedColumn(data.columns));
      } else if (step === "confirm") {
        if (response.status !== 202 || !data.run_id) throw Error();
        setRunId(data.run_id);
        onStart(data.run_id);
      } else {
        setResult(data);
        requestAnimationFrame(() => {
          const preview = target.current;
          if (!preview || !preview.getClientRects().length) return;
          preview.focus({ preventScroll: true });
          preview.scrollIntoView({
            behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
            block: "start",
          });
        });
      }
    } catch {
      setError("Не удалось получить ответ сервера. Проверьте подключение и повторите попытку.");
    } finally { setBusy(undefined); }
  }

  function choose(source?: File, demo = false) {
    if (busy) return;
    invalidate();
    setFile(source);
    setColumn("");
    setMeta(undefined);
    setSeparator("");
    setPolicy("first_only");
    setFrom(demo ? "2026-01-01" : "");
    setTo(demo ? "2026-01-31" : "");
    if (input.current) input.current.value = "";
    if (!source) return;
    if (source.size > 5242880) { setError("Файл превышает 5 МиБ. Выберите файл меньшего размера."); return; }
    void submit("headers", source, "");
  }

  async function sample() {
    setBusy("headers");
    try {
      const res = await fetch("/transfers-demo.csv");
      if (!res.ok) throw Error();
      choose(new File([await res.blob()], "transfers-demo.csv", { type: "text/csv" }), true);
    } catch { setBusy(undefined); setError("Не удалось открыть пример. Повторите попытку."); }
  }

  const isCsv = file?.name.toLowerCase().endsWith(".csv");
  const problem = error && <div role="alert" className="import-error">{error}
    {!expires && <button onClick={session}>Получить сессию</button>}
  </div>;
  return <div className="importer">
    <div className="heading">
      <div>
        <h1>Импорт отзывов</h1>
        <p>Найдите повторяющиеся проблемы в отзывах о переводах, проверьте исходные цитаты
          и подготовьте карточки для исследования.</p>
      </div>
      <span className="session"><Glyph name="clock" />{expires ? "Сессия до " + expires : "Нет активной сессии"}</span>
    </div>
    {!result && problem}
    <div className={file ? "setup" : "setup awaiting-file"}>
      <section className="panel">
        <h2><span>1</span>Файл с отзывами</h2>
        <input hidden ref={input} type="file" accept=".csv,.xlsx" aria-label="Загрузить файл"
          disabled={!!busy || !expires} onChange={event => choose(event.target.files?.[0])} />
        {file ? <div className="selected-file">
          <div className="file-row"><Glyph name="file" />
            <strong>{file.name}</strong><button aria-label="Убрать файл" disabled={!!busy} onClick={() => choose()}><Glyph name="close"/></button>
          </div>
          {meta && <p>{meta.row_count} записей · {meta.columns.length} столбцов{meta.sheet && " · Лист «" + meta.sheet + "»"}</p>}
          {meta?.warnings.map(w => <p key={w}>{w}</p>)}
          {isCsv && <details className="parsing" ref={parsing}>
            <summary>Параметры разбора</summary>
            <label>Разделитель CSV
              <select value={separator} disabled={!!busy || !expires} onChange={e => {
                const value = e.target.value;
                setMeta(undefined); setColumn(""); setSeparator(value); setPolicy("first_only");
                void submit("headers", file, value);
              }}>
                <option value="">Автоматически</option><option value=",">Запятая</option><option value=";">Точка с запятой</option>
              </select>
            </label>
          </details>}
          {!meta && !busy && expires && <button className="link" onClick={() => submit("headers")}>Повторить чтение</button>}
          {meta && column && <div className="snippet"><small>Пример из столбца</small>
            <p>{meta.examples.map(row => row[meta.columns.indexOf(column)]).find(Boolean) || "Нет примеров"}</p>
          </div>}
        </div> : <>
          <button type="button" className="sample" disabled={!!busy || !expires} onClick={sample}>
            <Glyph name="table"/>
            <span>Попробовать на примере<small>CSV с синтетическими отзывами о переводах</small></span>
            <Glyph name="arrow"/>
          </button>
          <button type="button" className={"drop" + (drag ? " over" : "")} disabled={!!busy || !expires}
            onClick={() => input.current?.click()} onDragOver={e => { e.preventDefault(); setDrag(true); }}
            onDragLeave={() => setDrag(false)} onDrop={e => {
              e.preventDefault(); setDrag(false);
              if (e.dataTransfer.files.length === 1) choose(e.dataTransfer.files[0]);
              else setError("Перетащите один файл.");
            }}>
            <Sheets/><strong>Перетащите файл сюда</strong><small>CSV или XLSX · до 5 МиБ · до 500 записей</small>
            <span className="primary"><Glyph name="upload"/>Выбрать файл</span>
          </button>
        </>}
        <p className="notice"><Glyph name="shield"/>Используйте только синтетические отзывы без персональных данных.</p>
        {live && <p className="notice">Предпросмотр локальный. При запуске тексты пригодных отзывов
          и номера строк отправятся в Mozg AI (openai/gpt-6-luna). При исчерпании лимита разбор остановится.</p>}
        {window.location.hostname.endsWith(".onrender.com") && (
          <p className="notice"><Glyph name="clock"/>После простоя запуск может занять около минуты.
            Сессия действует 24 часа. Демо-база доступна 30 дней с момента её создания.
            Скачайте нужные карточки до окончания сессии.</p>
        )}
      </section>
      <section className="panel settings">
        <h2><span>2</span>Настройки импорта</h2>
        {!file && <p className="settings-note">Выберите файл или пример, чтобы указать столбец и период.</p>}
        <fieldset disabled={!meta || !!busy || !expires}>
          <label>Столбец с отзывами
            <select value={column} onChange={e => { invalidate(); setPolicy("first_only"); setColumn(e.target.value); }}>
              <option value="">{meta ? "Выберите столбец" : "Сначала выберите файл"}</option>
              {meta?.columns.map(name => <option key={name}>{name}</option>)}
            </select>
          </label>
          <div className="dates">
            <label>Начало периода<input type="date" value={from} onChange={e => {invalidate(); setFrom(e.target.value);}} /></label>
            <label>Конец периода<input type="date" value={to} onChange={e => {invalidate(); setTo(e.target.value);}} /></label>
          </div>
        </fieldset>
        <p className="settings-hint">{meta && !column ? "Выберите столбец с текстом отзыва." :
          "Если найдутся дубликаты, в предпросмотре можно выбрать, как их учитывать."}</p>
        <button className="primary preview-button" disabled={!meta || !column || !!busy || !expires}
          onClick={() => submit("preview")}>Предпросмотр <Glyph name="arrow"/></button>
      </section>
    </div>
    {busy && <p className="progress" role="status">{actions[busy]}</p>}
    <div className="panel preview" ref={target} tabIndex={-1} role="region" aria-labelledby="preview-title">
      <h2 id="preview-title"><span>3</span>Предпросмотр</h2>
      {!result ? <div className="empty"><Glyph name="table"/>Здесь появятся исходные строки и результаты проверки файла.</div> :
        <>
          <div className="counts">
            {[["Всего строк",result.row_count],["Пригодно",result.eligible_count],["Дубликатов",result.duplicate_count],["Исключено",result.excluded_count]].map(([name,value]) =>
              <div key={name}><small>{name}</small><b>{value}</b></div>)}
          </div>
          {result.duplicate_count > 0 && <div className="policy">
            <label>
              <input type="checkbox" checked={policy === "keep_all"} disabled={!!busy || !expires || !!runId}
                onChange={e => {
                  const next = e.target.checked ? "keep_all" : "first_only";
                  setPolicy(next);
                  void submit("preview", file, separator, next);
                }}/>
              Учитывать копии как отдельные отзывы
            </label>
            <p>{policy === "first_only" ? "Из совпадающих отзывов учтён только первый." :
              "Каждая копия входит в число пригодных отзывов и влияет на доли групп."}</p>
          </div>}
          <div className="rows">
            <table><thead><tr><th>№</th><th>Исходный отзыв</th><th>Решение</th></tr></thead>
              <tbody>{result.rows.map(row => <tr key={row.source_row}>
                <td>{row.source_row}</td><td>{row.original_text?.trim() ? row.original_text : <em>Пустое поле</em>}</td>
                <td><span className={row.exclusion_reason ? "excluded" : "kept"}>
                  {row.exclusion_reason ? "Исключено · " + labels[row.exclusion_reason] : "Учтено"}
                  {row.duplicate_of && (row.exclusion_reason ? " строки " : " · Копия строки ") + row.duplicate_of}
                </span></td>
              </tr>)}</tbody>
            </table>
          </div>
          {problem}
          {runId ? <div className="success"><Glyph name="check"/>Запуск создан.
            <button className="link" onClick={() => onStart(runId)}>Открыть разбор</button>
            <button className="link" onClick={() => choose()}>Новый импорт</button></div>
            : !result.can_confirm ? <p className="hint">{result.eligible_count ? "Укажите обе даты и обновите предпросмотр." : "Нет пригодных отзывов. Выберите другой столбец или файл."}</p> :
              <div className="confirm">
                <label><input type="checkbox" checked={consent} disabled={!!busy} onChange={e => setConsent(e.target.checked)} />
                  Подтверждаю, что все отзывы синтетические{live && " и разрешаю их платную обработку в Mozg AI"}</label>
                <button className="primary" disabled={!consent || !!busy} onClick={() => submit("confirm")}>
                  {live ? "Запустить через Mozg AI" : "Запустить разбор"} <Glyph name="arrow"/></button>
              </div>}
        </>}
    </div>
  </div>;
}
