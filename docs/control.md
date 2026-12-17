# Операторская процедура 7B

Только локальный PowerShell из корня проекта с Git, окружением backend `.venv` и существующим томом PostgreSQL. HTTP остаётся в `demo`. Не включать `APP_MODE=live`. Реальный контроль ещё не разрешён. Владелец утвердил комплект 17.12.2026 после проверки целостности. До отдельного разрешения расходов допустимы только проверки без генерации.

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
