# Операторская процедура 7B

**Архив завершённого эксперимента. Оба допуска израсходованы.** Ниже сохранён протокол для проверки происхождения результатов. Не повторять генерацию. Владелец утвердил комплект 17.12.2026. Команды выполнялись локально из корня проекта с Git, окружением `.venv` и существующим томом PostgreSQL. HTTP остаётся в `demo`.

Одноразовость действует в пределах сохранённой БД. Миграции 0009 и 0010 фиксируют разные допуски. Повторный допуск привязан к прежним UUID, дате UTC и контрольным суммам. Из общего предела 20 попыток одна уже была потрачена, из оставшихся 19 использованы 18. Неиспользованное место не разрешает ещё один запуск. Восстановление только завершает учёт и сохраняет снимок. Новый том или откат БД лишает механизм гарантии одноразовости. Новый эксперимент потребует отдельного решения владельца о данных, расходах и доступе. Если такие исследования станут регулярными, стоит вынести допуски в отдельный журнал с атомарным погашением и неизменяемой историей.

## Повторная попытка 18.12.2026 UTC

Прежний запуск `f0206e4a-0936-4e66-b717-a85de0856d30` завершился без предсказаний. Вызов `e8a9f0b3-39a8-4769-a37f-452cef0d751e` занимает одно место из 20 даже после сверки на 0 кредитов. Уникальный идентификатор второй попытки хранится отдельно. Прежний снимок `.local/control/run.json` обязателен, его SHA-256 — `8acb92742b2b7781991de88496eda57f4429369d6e4b3232a0c0b6d6edc751ee`. Не удалять том, не менять счётчики и не запускать исходную команду повторно.

### До ввода ключа

Выполнить в отдельном PowerShell из корня проекта на той же БД. Ниже стандартные пользователь и имя БД, при необходимости подставить действующие. Если стенд уже остановлен, оставить его остановленным. До полуночи UTC и истечения ключа должно оставаться не менее 40 минут. Не запускать другие обработчики. Срок разрешения проверяется часами PostgreSQL по UTC.

```powershell
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
$lock = 'evaluation/gold.7b.lock.json'
$dir = '.local/control'
$out = "$dir/retry-20261218.json"
if (Test-Path $out) { throw 'Retry output already exists' }
& $py -m evaluation verify $lock
if ($LASTEXITCODE) { throw 'Lock mismatch' }
$env:POSTGRES_HOST = '127.0.0.1'
$env:POSTGRES_PORT = '55438'
$env:POSTGRES_USER = 'insight'
$env:POSTGRES_DB = 'insight'
$env:POSTGRES_PASSWORD = [Net.NetworkCredential]::new('', (Read-Host 'Пароль PostgreSQL' -AsSecureString)).Password
$env:LLM_CALLS_PER_RUN = '19'
$env:LLM_CALLS_PER_DAY = '20'
docker compose stop app
if ($LASTEXITCODE) { throw 'Stop failed' }
docker compose -f compose.yaml -f compose.control.yaml up -d --wait db
if ($LASTEXITCODE) { throw 'DB failed' }
& $py -m backend.prepare
if ($LASTEXITCODE) { throw 'Migration failed' }
& $py -m backend.reconcile status
if ($LASTEXITCODE) { throw 'Status failed' }
```

Сверить `resolved_at` и `credits="0"` именно у указанного вызова. Требуются `unresolved=0`, `payment_required=false`. Если `review_required=false`, пропустить следующий блок. Если `review_required=true`, владелец должен отдельно подтвердить снятие запрета и фактический доступный положительный остаток в кабинете. При сомнении остановиться. Не подставлять лимит ключа вместо остатка. Снятие запрета само по себе не запускает генерацию.

```powershell
$balance = Read-Host 'Подтверждённый доступный остаток в кредитах, через точку'
& $py -m backend.reconcile release --available-credits $balance --owner-approved
if ($LASTEXITCODE) { throw 'Release refused' }
```

```powershell
& $py -m evaluation.control_retry --status
if ($LASTEXITCODE) { throw 'Retry unavailable' }
```

Продолжать только при `control_retry_run_id=null` и `ready: 16 primary + 3 repair, 19 additional, 20 total`. Для исходной попытки должны быть `day_used=1` и `day_reserved=0`. Проверить лимит и срок выделенного ключа. План — 80 уникальных строк, 16 пакетов по 5, до 3 одиночных repair, максимум 19 новых обращений по одному с паузой 61 с. Нового бюджета кредитов эта процедура не выделяет.

### Архивная команда владельца от 18.12.2026

Допуск израсходован. Команда приведена для сверки с историей. Ключ вводился через скрытое приглашение. После фиксации допуска прерывание процесса не даёт нового разрешения.

```powershell
& $py -m evaluation.control_retry --approve-one-control-retry --out $out
$result = $LASTEXITCODE
& $py -m evaluation.control_retry --status
& $py -m backend.reconcile status
```

Код 0 — завершено, 2 — сохранён неполный снимок или неизвестен расход. При 1 или прерывании проверить `control_retry_run_id`. Если он занят и снимка нет, убедиться, что операторский процесс остановлен, выждать 120 секунд и выполнить **только** `& $py -m evaluation.control_retry --recover --out $out`. Эта команда не вызывает Mozg. При неизвестном расходе сохранить блокировку до новой сверки.

Проверить SHA-256 нового файла, `meta.original_run_id`, `meta.combined_calls` (оба запуска) и `usage.used_calls` (только повторная попытка). Сохранить оба снимка отдельно. Для оценки выполнить `& $py -m evaluation score control $out --lock $lock --out "$dir/report-retry"`. Проверку смысла цитат и возврат обычного Compose выполнить по разделу 4 с путями нового отчёта. Не объединять первую неудачу и вторую попытку как 160 отзывов.

---

**Архив исходного запуска.** Разделы 1–3 ниже описывают первый допуск, он уже использован.

## 1. Проверка и утверждение

Сравнить [кандидат](../evaluation/gold.7b.candidate.json) с [архивом M02](../evaluation/gold.lock.json). SHA-256 файла кандидата — `97683b5c2f58d8ba1e99d5af0d7cb53f3cfb046dd563648157d82a0b0c196dce`. Хеш комплекта — `daf946042d466bac1ddf34feb5d18e852e867cc4682542f5e98a9c6b8ce8b5d5`. Остановиться при любом расхождении. Сохранить Git HEAD и проверить отсутствие посторонних изменений.

```powershell
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
$lock = 'evaluation/gold.7b.lock.json'
$dir = '.local/control'
git status --short
git rev-parse HEAD
Get-FileHash evaluation/gold.7b.candidate.json -Algorithm SHA256
& $py -m evaluation check
if ($LASTEXITCODE) { throw 'Corpus check failed' }
& $py -m evaluation.control --plan
if ($LASTEXITCODE) { throw 'Plan failed' }
```

Ожидаются 90 исходных записей, 10 исключённых копий, 80 уникальных, 16 пакетов по 5, до 4 одиночных исправлений, максимум 20 вызовов, один одновременно. Длины пакетов — проверка вместимости очереди в символах. Они не предсказывают расход токенов.

**Фиксация уже выполнена.** [Финальный файл 7B](../evaluation/gold.7b.lock.json) имеет SHA-256 `eb3c4198fa98f35147e263d4131c8b5ea76da7e79014d8efd1a73c7a46e63ab3`. Перед запуском выполнить только проверку ниже и сравнить результат с сохранённой копией хеша. При несовпадении остановиться.

```powershell
& $py -m evaluation verify $lock
if ($LASTEXITCODE) { throw 'Lock mismatch' }
New-Item -ItemType Directory -Force $dir | Out-Null
```

<details>
<summary>Архив однократной фиксации. Повторно не выполнять</summary>

Решения по 120 строкам перенесены из неизменённого эталона. Архив M02 сохранён.

```powershell
New-Item -ItemType Directory -Force $dir | Out-Null
& $py -c "from evaluation.control import LOCK, plan, BASE; from evaluation.corpus import read_json,write_json; m=plan()[0]; assert m['sha256']=='daf946042d466bac1ddf34feb5d18e852e867cc4682542f5e98a9c6b8ce8b5d5'; write_json(BASE.parent/'.local/control/decisions.json',dict(sha256=m['sha256'],decisions=read_json(LOCK)['approved']['decisions']))"
if ($LASTEXITCODE) { throw 'Decisions failed' }
& $py -m evaluation freeze "$dir/decisions.json" --owner-approved --out $lock
if ($LASTEXITCODE) { throw 'Freeze failed' }
& $py -m evaluation verify $lock
if ($LASTEXITCODE) { throw 'Lock mismatch' }
```

</details>

## 2. Состояние перед запуском

Использовать отдельные сутки UTC без других вызовов и зарезервировать не менее 40 минут до полуночи и истечения ключа. Остановить другие процессы приложения на той же БД, включая фоновые обработчики. Пример для стандартных имени БД и пользователя. Ввести действующий пароль тома. При нестандартной конфигурации использовать свои значения. Не менять проект Compose и не пересоздавать том для обхода допуска.

```powershell
$env:POSTGRES_HOST = '127.0.0.1'
$env:POSTGRES_PORT = '55438'
$env:POSTGRES_USER = 'insight'
$env:POSTGRES_DB = 'insight'
$env:POSTGRES_PASSWORD = [Net.NetworkCredential]::new('', (Read-Host 'Пароль PostgreSQL' -AsSecureString)).Password
$env:LLM_CALLS_PER_RUN = '20'
$env:LLM_CALLS_PER_DAY = '20'
docker compose stop app
if ($LASTEXITCODE) { throw 'Stop failed' }
docker compose -f compose.yaml -f compose.control.yaml up -d --wait db
if ($LASTEXITCODE) { throw 'DB failed' }
& $py -m backend.prepare
if ($LASTEXITCODE) { throw 'Migration failed' }
& $py -m evaluation.control --status
if ($LASTEXITCODE) { throw 'Status failed' }
```

Требуются `control_run_id=null`, нулевые `unresolved, today_used, today_reserved` и ложные `review_required, payment_required, cooling_down`. Файл `.local/control/run.json` должен отсутствовать. При блокировке остановиться. Выделить отдельный ключ Mozg только после согласования расходов. Предложено **25 кредитов** на весь ключ, один одновременный запрос, один в минуту. Проверить настройки и записать остаток. Стоимость и достаточность лимита заранее неизвестны.

## 3. Один платный запуск только после отдельного разрешения

Команду выполняет владелец один раз. Ввести ключ только в скрытое приглашение терминала. CLI временно помещает ключ в окружение дочернего процесса. Интервал между окончанием вызова и следующим вызовом — 61 секунда. Модель `openai/gpt-6-luna` получает оригиналы с номерами, без эталона. Потолок выхода 6 000 на основной пакет и 1 200 на исправление. Повторов транспорта и смены модели нет.

```powershell
& $py -m evaluation.control --approve-one-control-run --out "$dir/run.json"
$result = $LASTEXITCODE
& $py -m evaluation.control --status
& $py -m backend.reconcile status
```

Код 0 означает завершение, 2 — сохранённый снимок с пропусками или неопределённым расходом. При 1 или прерывании проверить состояние. Не повторять генерацию. Если допуск занят и файл не создан, убедиться, что процесс остановлен, дождаться истечения 120 секунд захвата и выполнить `& $py -m evaluation.control --recover --out "$dir/run.json"`. Восстановление не отправляет запросов. Выполнить до истечения сессии. При `usage_unknown` сохранить блокировку, сверить данные с провайдером по [процедуре оператора](architecture.md). Повторным запуском пропуски не заполнять.

## 4. Снимок и отчёт

Сохранить неизменный снимок, SHA-256, UUID, UTC, число основных и исправляющих вызовов, причину остановки, подтверждённые токены, время и разницу кредитов по кабинету Mozg. Если расход неизвестен, отметить это отдельно. Время включает паузы. Проверить `transport=operator_http`, `mode=live` и 80 записей. Сначала сохранить предсказания, затем считать [метрики](evaluation.md).

```powershell
Get-FileHash "$dir/run.json" -Algorithm SHA256
& $py -m evaluation score control "$dir/run.json" --lock $lock --out "$dir/report"
if ($LASTEXITCODE) { throw 'Score failed' }
Copy-Item "$dir/report/quotes.json" "$dir/judgments.json"
```

Основной срез `all_rows` включает пропуски, `successful_only` вспомогательный. Привести micro/macro Precision, Recall и F1 по ключам и категориям, Exact Match, охват, пропуски и дословность цитат. Для отдельной смысловой оценки человек заполняет только `supported` в копии. Затем выполнить `& $py -m evaluation score control "$dir/run.json" --lock $lock --judgments "$dir/judgments.json" --out "$dir/reviewed"`.

После сохранения данных и сверки вернуть обычный Compose без публикации порта БД. Не удалять том. Закрыть отдельный PowerShell.

```powershell
Remove-Item Env:LLM_CALLS_PER_RUN, Env:LLM_CALLS_PER_DAY
docker compose up -d --wait --build
Remove-Item Env:POSTGRES_PASSWORD
```
