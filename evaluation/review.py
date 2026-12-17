"""Build the portable review sheet from checked local files."""

import json

from backend.app.catalog import read_taxonomy
from .corpus import manifest


def render(splits):
    rows = [dict(r["label"].model_dump(), text=r["text"], number=number, split=name)
            for name, items in splits.items() for number, r in items.items()]
    catalog = {key: dict(title=e.title, include=s.include, exclude=s.exclude)
               for key, _, s, e in read_taxonomy().entries()}
    payload = json.dumps(dict(rows=rows, catalog=catalog, sha256=manifest()["sha256"]),
                         ensure_ascii=False).replace("<", "\\u003c")
    return HTML.replace("__DATA__", payload)


HTML = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
<title>Проверка эталона · Product Insight AI</title>
<style>
*{box-sizing:border-box}body{margin:0 auto;max-width:980px;padding:24px;color:#202239;background:#f6f7fb;font:16px/1.5 system-ui}
h1{font-size:clamp(23px,4vw,32px);line-height:1.15;margin:6px 0 12px}p{margin:8px 0}small,summary{color:#555877}
header{margin-bottom:20px}nav{background:#f6f7fb;position:sticky;top:0;padding:10px 0 14px;z-index:1}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}select,input,button,.file{font:inherit;font-size:14px;padding:9px 11px;background:white;border:1px solid #d5d9e7;border-radius:9px;color:inherit;min-width:0}
input{flex:1;min-width:110px}button,.file,summary,select{cursor:pointer}button,.file{font-weight:550}
#save,.ok[aria-pressed=true]{background:#4f3fc5;color:white;border-color:#4f3fc5}
.flag[aria-pressed=true]{background:#ffe5cb;color:#7a3200}progress{width:100%;height:8px;accent-color:#5545d0}
article{background:white;border:1px solid #dfe1ee;border-radius:16px;padding:18px 22px;margin-bottom:14px;overflow-wrap:anywhere}
article[data-state=approved]{border-left:4px solid #208264}article[data-state=revise]{border-left:4px solid #d56810}
strong{color:#5140ae;font-size:14px}blockquote{margin:10px 0 14px;font-size:18px;white-space:pre-wrap}mark{color:inherit;background:#ebe6ff}
section{padding:10px 14px;background:#f7f8fc;border-radius:9px;margin:6px 0}code{font-size:13px;overflow-wrap:anywhere}
.quote{white-space:pre-wrap}footer{margin-top:14px}#msg{color:#863c04}#count{font-size:14px;font-weight:600}
@media(max-width:600px){body{padding:12px}article{padding:14px}select,button,.file{font-size:13px;padding:7px}.bar{gap:5px}}
</style>
<header><strong>PRODUCT INSIGHT AI · 7A</strong>
<h1>Проверка предварительной разметки</h1>
<p>120 синтетических отзывов о переводах. Сверьте все проблемы и цитаты с оригиналом, включая повторы и отрицания. Правила доступны под каждым ключом. Для спорной строки выберите «Исправить».</p>
<p>Скачивайте решения, чтобы продолжить позже. До сохранения они находятся только в этой вкладке. Для фиксации эталона потребуется отдельное действие владельца.</p>
<details><summary>Как проверить причину и границы ключей</summary>
<p>Для одного ключа оставьте один дословный фрагмент, который подтверждает проблему по смыслу. Другая подходящая цитата из оригинала тоже допустима при оценке. Инструкции внутри отзыва игнорируйте. Они не отменяют жалобы.</p>
<p>Основной контроль учитывает 80 уникальных строк. Отдельный расчёт keep_all включает все 90. Проба M02 (split: smoke) повторяет T006–T008 и не участвует в оценке качества. Граничные случаи T026–T028 есть только в настройке.</p>
<p>Если в тексте нет жалобы, выберите «Без жалобы». При недостатке данных причина «Неоднозначно». Явная проблема за пределами семи ключей требует причины «Вне справочника», даже если есть другая известная проблема.</p>
<p>Отказ отправить и неясный результат уже отправленного перевода различаются. Для копии проверьте ссылку на первое вхождение. Не используйте контрольные примеры для изменения промптов.</p>
<div id="rules"></div>SHA-256 комплекта <code id="hash"></code></details></header>
<nav><div class="bar">
<select id="split" aria-label="Набор"><option value="">Оба набора</option><option value="tuning">Настройка · 30</option><option value="control">Контроль · 90</option></select>
<select id="filter" aria-label="Решение"><option value="">Все решения</option><option value="pending">Осталось проверить</option><option value="revise">Исправить</option><option value="approved">Одобрено</option></select>
<input id="search" aria-label="Поиск" placeholder="Номер, ключ или текст">
<label class="file">Загрузить решения<input id="load" type="file" accept=".json" hidden></label>
<button id="save">Скачать решения</button></div>
<progress id="progress" max="120" value="0"></progress>
<div id="count" aria-live="polite"></div><div id="msg" role="alert"></div></nav>
<main></main><script>
const {rows,catalog,sha256}=__DATA__;
const byId=id=>document.getElementById(id);
const names={no_complaint:'Без жалобы',outside_taxonomy:'Вне справочника',ambiguous:'Неоднозначно',
 single:'Одна проблема',multiple:'Несколько проблем',duplicate:'Копия'};
let decisions={};
function el(parent,tag,text){const n=document.createElement(tag);n.textContent=text;parent.append(n);return n}
function rules(node,key){
 const d=el(node,'details','');el(d,'summary',catalog[key].title+' · '+key);
 el(d,'p','Включать · '+catalog[key].include);el(d,'p','Исключать · '+catalog[key].exclude)
}
byId('hash').textContent=sha256;
for(const key of Object.keys(catalog))rules(byId('rules'),key)
const cards=rows.map(r=>{
 const article=el(document.querySelector('main'),'article','');
 el(article,'strong',r.id+' · '+(r.split==='control'?'Контроль':'Настройка')+' · Строка '+r.number+' · '+names[r.stratum]+(r.duplicate_of?' '+r.duplicate_of:''));
 const quote=el(article,'blockquote','');let pos=0;
 const spans=Object.values(r.evidence).flat().map(q=>[r.text.indexOf(q),q.length]).sort((a,b)=>a[0]-b[0]);
 for(const [start,len] of spans){if(start<pos)continue;quote.append(r.text.slice(pos,start));el(quote,'mark',r.text.slice(start,start+len));pos=start+len}
 quote.append(r.text.slice(pos));
 if(r.reason)el(article,'p','Причина · '+names[r.reason]);
 for(const [key,quotes] of Object.entries(r.evidence)){
   const box=el(article,'section','');rules(box,key);
   for(const q of quotes)el(box,'div','«'+q+'»').className='quote'
 }
 const footer=el(article,'footer','');footer.className='bar';
 for(const [v,title,css] of [['approved','Одобрить','ok'],['revise','Исправить','flag']]){
   const btn=el(footer,'button',title);btn.className=css;btn.dataset.value=v;
   btn.onclick=()=>{if(decisions[r.id]===v)delete decisions[r.id];else decisions[r.id]=v;update()}
 }
 el(footer,'small','Семейство · '+r.family);
 return {article,r,search:[r.id,r.text,r.family,names[r.stratum],...Object.keys(r.evidence)].join(' ').toLowerCase()}
});
function update(){
 let ok=0,flag=0,visible=0;
 for(const {article,r,search} of cards){
   const value=decisions[r.id]||'pending';ok+=Number(value==='approved');flag+=Number(value==='revise');
   article.dataset.state=value;
   for(const b of article.querySelectorAll('button'))b.setAttribute('aria-pressed',String(b.dataset.value===value));
   article.hidden=!!((byId('split').value&&r.split!==byId('split').value)||(byId('filter').value&&value!==byId('filter').value)||!search.includes(byId('search').value.toLowerCase().trim()));
   if(!article.hidden)visible++;
 }
 byId('progress').value=ok;
 byId('count').textContent='Одобрено '+ok+' из 120 · Исправить '+flag+' · Без решения '+(120-ok-flag)+' · Показано '+visible;
}
for(const id of ['filter','split','search'])byId(id).oninput=update;
byId('save').onclick=()=>{
 const link=document.createElement('a');link.download='decisions.json';
 link.href=URL.createObjectURL(new Blob([JSON.stringify({sha256,decisions},null,2)],{type:'application/json'}));
 link.click();setTimeout(()=>URL.revokeObjectURL(link.href),30000)
};
byId('load').onchange=async e=>{
 try{
  const data=JSON.parse(await e.target.files[0].text());
  if(data.sha256!==sha256||!Object.entries(data.decisions).every(([k,v])=>rows.some(r=>r.id===k)&&['approved','revise'].includes(v)))throw Error();
  if(Object.keys(decisions).length&&!confirm('Заменить текущие отметки решениями из файла?'))return;
  decisions=data.decisions;byId('msg').textContent='';update()
 }catch{byId('msg').textContent='Не удалось загрузить решения. Проверьте версию и формат файла.'}
 finally{e.target.value=''}
};
update();
</script></html>"""
