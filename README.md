# lab-checker

Учебная система онлайн-школы: приём сдач, валидация, заменяемые анализаторы и поиск сходства.
Текущее состояние — ЛР 4, траектория Backend, основной уровень. Сданный код анализируется только как данные и никогда не выполняется. Состав: CLI и FastAPI, PostgreSQL, очередь с повторами и восстановлением, структурные журналы, решения преподавателя, Docker Compose.

## Установка

Нужен Python 3.12 или новее; проверено на 3.14.4.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Запуск

Импорт сдач и анализаторы ЛР 1:

```bash
lab-checker import data/submissions.jsonl
lab-checker import data/submissions.jsonl --assignments data/assignments.json --analyzers length
lab-checker import data/invalid_submissions.jsonl
```

В stdout выводится один JSON с полями `accepted`, `duplicate` и `errors` (у каждой ошибки есть
`line_no`). С `--assignments` добавляются `reports` и `analysis_errors`. Диагностика пишется в stderr.
Коды выхода: 0 — всё успешно; 1 — ошибки отдельных строк или анализа при частичном успехе;
2 — недоступный источник (`source_unavailable`) или конфигурация (`configuration_error`).

Поиск top-k похожих сдач из корпуса ЛР 2:

```bash
lab-checker compare data/similarity_corpus.jsonl \
  --assignments data/assignments.json \
  --submission-id tune-f01-v1 --strategy full --top-k 3
lab-checker compare data/similarity_corpus.jsonl \
  --assignments data/assignments.json \
  --submission-id tune-f01-v1 --strategy index --top-k 3
```

`full` выполняет полный перебор и включает определённые нулевые score. `index` сначала объединяет
postings общих 3-грамм и возвращает только положительные кандидаты. Ответ содержит `candidates`,
двусторонние evidence, сведения о шаблоне, `index_version`, число проверенных кандидатов и ошибки.
Self-match, другой `assignment_id` и другая версия того же студента исключаются.

## HTTP API и постоянное состояние

Для API нужны PostgreSQL 16 и Docker. Пример локального запуска:

```bash
docker run --name lab-checker-postgres \
  -e POSTGRES_USER=lab_checker -e POSTGRES_PASSWORD=local-password \
  -e POSTGRES_DB=lab_checker -p 127.0.0.1:5432:5432 -d postgres:16
cp .env.example .env
cp data/auth.example.json data/auth.local.json
# Замените пароль и оба токена на локальные случайные значения.
set -a; source .env; set +a
alembic upgrade head
lab-checker-api
```

Переменные задаются окружением; `.env` и `data/auth.local.json` не версионируются. В auth-файле каждый
непрозрачный токен соответствует роли `student` или `teacher`; у преподавателя перечислены доступные
`assignment_ids`. Это фиксированная учебная аутентификация, а не управление аккаунтами.

Маршруты:

- `POST /submissions` — принять свою сдачу; `201` для новой, `200` для дубликата, `409` для конфликта;
- `POST /submissions/{id}/analysis` с `{"analyzer_id":"length","idempotency_key":"..."}` — поставить
  анализ; `202` для нового job, `200` для повтора того же ключа и нагрузки;
- `GET /jobs/{id}` — опросить состояние;
- `GET /submissions/{id}/reports` — получить отчёты своей сдачи;
- `POST /jobs/{id}/cancel` — отменить ожидающее или выполняющееся задание;
- `POST /reports/{id}/decisions` — сохранить решение преподавателя;
- `GET /submissions/{id}/decisions` — получить историю решений по своей сдаче;
- `GET /jobs/summary` — получить преподавателю сводку статусов, времени и повторов;
- `GET /health/live` — проверить, что процесс отвечает;
- `GET /health/ready` — проверить исполнитель и соединение с PostgreSQL.

Student видит только свои сдачи, Teacher — сдачи своих заданий. Несуществующий объект даёт `404`, чужой
существующий — `403`; неизвестный токен — `401`. Переполнение очереди возвращает `503 queue_full`, сдача
остаётся сохранённой. Одинаковый `idempotency_key` с другой нагрузкой возвращает `409`. Неготовый
исполнитель возвращает `503 service_unavailable`; live-процесс с недоступной БД имеет readiness `503`.

Статусы job: `queued`, `running`, `succeeded`, `failed`, `canceled`, `timeout`. Поля и временные отметки
описаны в `AnalysisJob` в `src/lab_checker/models.py`. Отчёт и статус `succeeded` записываются одной
транзакцией. Повторное сохранение того же отчёта идемпотентно, а `analysis_reports.job_id` ограничивает
job одним каноническим отчётом. Повторный анализ после `failed` требует нового `idempotency_key`.

`max_attempts`, `retry_backoff` и `retry_jitter` задают конечную политику повторов. `AnalysisFailure` —
permanent-ошибка без повтора; `TransientAnalysisError`, тайм-аут и временный сбой зависимости повторяются
с экспоненциальным backoff и управляемым jitter. При исчерпании попыток фиксируется `failed` либо
`timeout`. Каждая попытка хранится отдельно в `analysis_attempts`; её ошибка не затирает предыдущие.

Пауза перед повтором ограничена 60 секундами. Попытка фиксируется до паузы.
При временной потере связи с БД исполнитель ждёт восстановления и сверяет статус перед
новым вычислением. Ожидание доступности БД не расходует попытки анализа. При недоступной
БД на старте API повторяет инициализацию раз в секунду после ошибки подключения.

Порог сходства приложения равен 1/15 по результатам настройки ЛР 2.
Для заданий similarity в API хеш включает конфигурацию сравнения. Старые ключи после
изменения конфигурации требуют нового запроса с новым ключом.

При запуске сохранённые `queued` возвращаются в очередь. Прерванная `running` попытка получает
`error_code=interrupted`, после чего job повторяется, если остались попытки, иначе становится `failed`.
Crash после commit успешного отчёта не запускает вычисление повторно. Допускается только один экземпляр
worker: startup-проход не координируется с другими процессами.

Журналы `lab_checker.jobs` содержат JSON-поля `correlation_id`, `job_id`, `attempt_no`, `status`,
`duration_ms`, `error_code`, `analyzer_version`. Полный код, текст сдачи, токены, секреты и сообщения
исключений в структурные события не передаются.

`TeacherDecision` имеет поля `decision_id`, `report_id`, `teacher_id`, `outcome`, `rationale`,
`created_at`. Допустимые outcome: `no_issue`, `needs_clarification`, `policy_violation`. Для последнего
нужно непустое обоснование. Каждое решение добавляется в историю; анализатор решения не создаёт.
Студент видит outcome и rationale как разрешённую обратную связь по своей работе.

## Релиз через Docker Compose

```bash
cp .env.example .env
cp data/auth.example.json data/auth.local.json
# Замените POSTGRES_PASSWORD, пароль в LAB_CHECKER_DATABASE_URL и оба токена.
docker compose up --build -d
docker compose ps
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
```

Compose поднимает PostgreSQL 16 и один API/worker, применяет `alembic upgrade head` до запуска сервера и
проверяет health обоих сервисов. Данные БД сохраняются в volume `postgres_data`; auth-файл монтируется
только для чтения. Порт API доступен только на `127.0.0.1`. Остановка `docker compose down` сохраняет
volume с историей.

Сквозной синтетический сценарий:

```bash
export LAB_CHECKER_STUDENT_TOKEN='<student-токен из data/auth.local.json>'
export LAB_CHECKER_TEACHER_TOKEN='<teacher-токен из data/auth.local.json>'
python scripts/demo_release.py
```

Сценарий отправляет AI-декларацию, запускает `length`, ждёт отчёт, сохраняет решение преподавателя и
читает студенческую обратную связь. Повторный запуск использует тот же ключ анализа и добавляет новое
решение в историю. Токены в вывод не попадают.

## Проверки и эксперимент

```bash
ruff check .
ruff format --check .
mypy src tests scripts
pytest
python scripts/benchmark_import.py
python scripts/build_similarity_corpus.py
python scripts/run_similarity_experiment.py --repeats 3 --seed 42
python scripts/benchmark_jobs.py --repeats 3 --jobs 20 --seed 42
python scripts/benchmark_reliability.py --repeats 3 --jobs 20 --seed 42
```

Интеграционные тесты используют PostgreSQL. По умолчанию URL —
`postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/lab_checker_test`; его можно заменить через
`LAB_CHECKER_TEST_DATABASE_URL`. Имя отдельной тестовой базы должно заканчиваться на `_test`.
Требуется право создания схем. Для каждого теста создаётся случайная схема и удаляется только она.
Не задавайте одинаковые URL приложения и тестов при запуске pytest. CI поднимает PostgreSQL 16 и отдельно проверяет миграцию на Python 3.12.

Эксперимент создаёт `reports/lab-2-experiment.json`: конфигурацию, хеши корпуса и разметки, split,
порог, метрики, ошибки, версии индекса и сырые повторы измерений. Нагрузочные записи синтетические,
создаются во временном каталоге и не участвуют в оценке качества. Требуется не меньше трёх повторов.
Человекочитаемый отчёт — `reports/lab-2.md`.

Замер ЛР 4 создаёт `reports/lab-4-benchmark.json`: сравнивает обычный прогон и одну transient-ошибку на job с успешным повтором. Сохраняются три сырых повтора, медианы wall time и throughput, ошибки и число retry. Нагрузка синтетическая; человекочитаемый отчёт — `reports/lab-4.md`.

Те же статические проверки и тесты запускает GitHub Actions на Python 3.12–3.14. Отдельная джоба
собирает wheel, устанавливает его в чистое окружение и запускает CLI.

## Формат данных

Все данные в `data/` синтетические. `submissions.jsonl` содержит 12 публичных сдач из ноутбука,
`invalid_submissions.jsonl` — ошибки, дубликат и конфликт.

Сдача, версия схемы 1:

| Поле | Тип | Правило |
|---|---|---|
| `schema_version` | `int` | только 1; `bool` не допускается |
| `submission_id`, `student_id`, `assignment_id` | `str` | непустая после `strip()` |
| `submitted_at` | `str` | ISO 8601 с часовым поясом, хранится в исходном виде |
| `text`, `code` | `str` | хотя бы одно непустое после `strip()` |
| `template_id` | `str` или `null` | строка непустая |
| `ai_declaration` | объект | `used`, `tool`, `purpose`, `verified_by_student` |

При `used=true` поля `tool` и `purpose` обязательны. Неизвестные поля отклоняются, типы не
приводятся. В JSON запрещены повторные ключи и `NaN`/`Infinity`. Пустая строка JSONL считается
ошибкой `invalid_json`, чтение продолжается. Ошибка: `{"code", "field", "message"}`.

Задание (`assignments.json`) — список объектов с полями `assignment_id`, `allowed_template`,
`requirements`.

Корпус `similarity_corpus.jsonl` добавляет к каждой сдаче:

| Поле | Назначение |
|---|---|
| `family_id` | Семейство общего происхождения; целиком находится в одном split |
| `parent_id` | Исходная версия внутри семейства или `null` |
| `transformation` | Синтетическое происхождение и преобразование варианта |
| `split` | `tuning` для выбора порога или `evaluation` для итоговой оценки |

Эти поля принадлежат отдельному DTO корпуса и не меняют схему/хеш `Submission`. В
`similarity_pairs.jsonl` каждая строка содержит `left_id`, `right_id`, `derivation_relation` и
`template_only`. Разметка описывает построение учебного примера, а не вердикт о плагиате.

## Устройство

```
src/lab_checker/
  models.py              Submission, AnalysisReport, AnalysisJob и TeacherDecision
  parsing.py             строгие DTO Pydantic и преобразование в домен
  sources.py             ленивые JSONL и in-memory источники
  services.py            приём сдач
  repositories.py        in-memory хранение и итерация снимка
  analysis.py            Analyzer, AnalysisContext, реестр, проверка отчёта
  analyzers.py           LengthAnalyzer и TemplateAnalyzer
  templates.py           точные диапазоны разрешённого шаблона
  similarity.py          tokenize, n-граммы, Jaccard и двусторонние evidence
  corpus.py              DTO корпуса, потоковое чтение, manifest и разметка
  comparison.py          сервис top-k, парный кеш и инвертированный индекс
  similarity_analyzer.py адаптер сходства к общему Analyzer
  evaluation.py          порог, матрица ошибок, precision/recall/F1 и отказы
  bootstrap.py           сборка зависимостей
  adapter.py             тестовый адаптер вместо HTTP
  cli.py                 команды import и compare
  isolated.py            отдельный процесс штатного анализатора API
  execution.py           asyncio-очередь, повторы, восстановление, тайм-ауты и отмена
  retry.py               max_attempts, экспоненциальный backoff и jitter
  observability.py       структурные события и сводка заданий
  job_service.py         постановка, опрос, отмена и решения преподавателя
  job_store.py           контракт хранения и in-memory реализация
  persistence.py         SQLAlchemy, атомарность, попытки, отчёты и решения
  auth.py                фиксированные токены и права Principal
  http_api.py            FastAPI, health-checks и сборка приложения ЛР 4
  testing.py             управляемый анализатор для конкурентных тестов
```

Схема БД и её изменения находятся в `alembic/`: `submissions`, `analysis_jobs`, `analysis_attempts`,
`analysis_reports`, `teacher_decisions`. Сдача и отчёт хранятся в JSONB вместе с техническими колонками;
попытка идентифицируется парой `(job_id, attempt_no)`, решение ссылается на отчёт. Каждая операция
использует собственную AsyncSession; сессии не разделяются между параллельными задачами.

Ключ парного кеша включает SHA-256 обеих версий сдачи и полную конфигурацию. Evidence ориентированы,
поэтому обратный порядок пары имеет отдельный ключ. Индекс версионируется содержимым корпуса,
реализацией и конфигурацией. Сервис работает с фиксированным снимком: после изменения корпуса или
шаблона создаётся новый экземпляр.

## Ограничения

- Хранилище, кеш и индекс CLI находятся в памяти; API использует PostgreSQL для сдач, job и отчётов.
- Очередь и executor существуют в одном процессе; PostgreSQL сохраняет состояние, но не является
  брокером доставки. Поддерживается один экземпляр worker; координации нескольких процессов нет.
  Восстановление выполняет явный startup-проход, поэтому горизонтальное масштабирование API недопустимо.
- Штатный API запускает каждую попытку в отдельном процессе Python, завершает его при отмене
  и тайм-ауте. Запуск интерпретатора и передача данных входят в тайм-аут вычисления.
  Внедрённые тестовые фабрики используют потоки. Слот занят до реального выхода функции.
  Остановка ждёт их до одной секунды, но зависший поток может удерживать интерпретатор.
  Задержка перед повтором занимает worker.
  Масштабные выводы ограничены синтетическими замерами до 20 заданий и прежними экспериментами ЛР 2–3.
- Аутентификация использует фиксированные локальные токены без регистрации, ротации и отзыва. Rationale
  решения считается видимым студенту; отдельных внутренних заметок преподавателя нет.
- Остановленный executor создаётся заново при следующем запуске приложения. Неожиданный отказ worker
  отключает readiness и требует перезапуска сервиса для восстановления его заданий.
- Снимок всех сдач для анализатора сходства находится в памяти и требует нового чтения для каждого job.
- Потоковое чтение не ограничивает память полного индекса: при N документах и L признаках возможны
  до O(N·L) хранимых связей, плюс координаты и кеш.
- Score — сигнал для ручного разбора, а не доказательство нарушения, общего происхождения или
  корректности кода. Решение принимает преподаватель.
- Метрики получены на маленьком синтетическом корпусе и не переносятся на реальных студентов.
