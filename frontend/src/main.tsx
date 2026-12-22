import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";
import { ImportScreen, Glyph } from "./ImportScreen";
import "./import.css";
import { History, RunScreen } from "./RunScreen";
import "./runs.css";

type Issue = {
  key: string;
  title: string;
  category: string;
  definition: string;
  include: string;
  exclude: string;
  example: string;
  hypothesis: string;
  question: string;
};

type Catalog = { version: string; mode: "demo" | "live"; items: Issue[] };

const paths = {
  search: "M19 19l-4-4 M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0",
  arrow: "m9 6 6 6-6 6",
  recipient: "M16 21v-2a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v2 M13.5 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0 M17 9h5m-2.5-2.5v5",
  confirmation: "m12 2 8 3v6q0 7-8 11-8-4-8-11V5z M8.5 12l2.5 2.5 5-5",
  sending: "M3 10 21 3l-7 18-3-8-8-3z M11 13 21 3",
  result: "M4 20V4a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v17l-4-2-4 2-4-2-4 2z M8 8h8M8 12h5",
  check: "m5 12 4 4 10-10",
  close: "M6 6l12 12M6 18 18 6",
  idea: "M9 21h6m-6-4q0-2-2-4a7 7 0 1 1 10 0q-2 2-2 4z",
  chat: "M4 4h16v13H9l-5 4z M8 9h8m-8 4h5",
};

function Icon({ name }: { name: keyof typeof paths }) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

function Details({ issue }: { issue: Issue }) {
  return <article aria-live="polite">
    <div className="tag">{issue.category}</div>
    <h2>{issue.title}</h2>
    <p>{issue.definition}</p>
    <blockquote>
      <span className="label"><Icon name="chat" />Синтетический пример</span>
      «{issue.example}»
    </blockquote>
    <div className="rules">
      <section><h3><span className="yes"><Icon name="check" /></span>Когда включать</h3><p>{issue.include}</p></section>
      <section><h3><span className="no"><Icon name="close" /></span>Когда исключать</h3><p>{issue.exclude}</p></section>
    </div>
    <section className="research">
      <h3><Icon name="idea" />Гипотеза для проверки</h3><p>{issue.hypothesis}</p>
      <h3>Вопрос для исследования</h3><p>{issue.question}</p>
    </section>
  </article>;
}

function Directory({ catalog }: { catalog: Catalog }) {
  const [query, setQuery] = useState("");
  const [selection, select] = useState(catalog.items[0]?.key);
  const items = catalog.items.filter(item =>
    [item.title, item.category, item.definition].join(" ").toLowerCase().includes(query.trim().toLowerCase())
  );
  const current = items.find(item => item.key === selection) ?? items[0];
  return <div className="directory">
    <aside>
      <div className="list-title">Проблемы <span>{items.length}</span></div>
      <label className="search"><Icon name="search" />
        <input aria-label="Поиск по справочнику" placeholder="Поиск по справочнику" type="search"
          value={query} onChange={event => setQuery(event.target.value)} />
      </label>
      <nav aria-label="Проблемы">
        {items.map(item => <button key={item.key} aria-pressed={item === current}
          onClick={() => select(item.key)}>
          <span className="symbol"><Icon name={item.key.split("/")[0] as keyof typeof paths} /></span>
          <span><small>{item.category}</small>{item.title}</span><Icon name="arrow" />
        </button>)}
      </nav>
    </aside>
    {current ? <Details issue={current} /> : <div className="message">
      <h2>{query ? "Совпадений нет" : "Справочник пуст"}</h2>
      {query && <button onClick={() => setQuery("")}>Сбросить поиск</button>}
    </div>}
  </div>;
}

function App() {
  const [page, setPage] = useState<"import" | "catalog" | "history" | "run">("import");
  const [runId, setRunId] = useState("");
  function openRun(id: string) {
    setRunId(id);
    setPage("run");
    window.scrollTo(0, 0);
  }
  const [catalog, setCatalog] = useState<Catalog>();
  const [failed, setFailed] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    setFailed(false);
    fetch("/api/v1/taxonomy", { signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw Error();
        const data = await response.json();
        if (!["demo", "live"].includes(data.mode) || !Array.isArray(data.items)) throw Error();
        setCatalog(data);
      })
      .catch(() => setFailed(true))
      .finally(() => clearTimeout(timeout));
    return () => { clearTimeout(timeout); controller.abort(); };
  }, [attempt]);

  return <>
    <a className="skip" href="#main">К содержанию</a>
    <header><div className="wrap">
      <div className="brand"><span className="logo"><i /><i /><i /></span>Product Insight <b>AI</b></div>
      <div className="tabs" role="group" aria-label="Разделы">
        <button aria-pressed={page === "import"} onClick={() => setPage("import")}><Glyph name="upload" />Импорт отзывов</button>
        <button aria-pressed={page === "history" || page === "run"} onClick={() => setPage("history")}><Glyph name="clock" />История</button>
        <button aria-pressed={page === "catalog"} onClick={() => setPage("catalog")}><Glyph name="book" />Справочник</button>
      </div>
      <div className="mode"><span />{!catalog ? "Проверяем режим…" : catalog.mode === "live"
        ? "Live · Mozg AI · платная обработка" : "Демо-режим, не реальная работа модели"}</div>
    </div></header>
    <main className="wrap" id="main" tabIndex={-1}>
      <div hidden={page !== "import"}>{catalog ? <ImportScreen mode={catalog.mode} onStart={openRun} />
        : failed ? <div role="alert">Не удалось проверить режим. <button onClick={() => retry(attempt + 1)}>Повторить</button></div>
        : <p role="status">Загружаем настройки…</p>}</div>
      {page === "history" && <History open={openRun} />}
      {page === "run" && <RunScreen key={runId} id={runId} back={() => setPage("history")} />}
      <div hidden={page !== "catalog"}>
      <div className="heading">
        <div><h1>Справочник проблем</h1><p>Переводы по номеру телефона</p></div>
        {catalog && <code>{catalog.version}</code>}
      </div>
      {failed ? <div className="message" role="alert">Не удалось загрузить справочник.
        <button onClick={() => retry(attempt + 1)}>Повторить</button></div>
        : catalog ? <Directory catalog={catalog} /> : <p role="status">Загружаем справочник…</p>}
      <footer>Примеры составлены для демонстрации. Они не содержат отзывов реальных клиентов.</footer>
      </div>
    </main>
  </>;
}

createRoot(document.getElementById("root")!).render(<App />);
