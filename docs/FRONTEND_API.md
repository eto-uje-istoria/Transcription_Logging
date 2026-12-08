# Контракт REST

Локальный API по умолчанию доступен на `http://localhost:8000`. Swagger доступен по `/docs`, схема по `/openapi.json`. Если локальный интерфейс использует другой origin, добавьте его точное значение в `CORS_ALLOWED_ORIGINS`. Все идентификаторы — UUID. Дата записи передаётся как `YYYY-MM-DD`. Системное время передаётся в UTC в ISO 8601. Позиции реплик, чанков и ссылок измеряются в секундах от начала записи.

## Авторизация и выбор редакции

Чтение по умолчанию использует опубликованный снимок. В запросах, поддерживающих `view`, передайте `view=draft` и заголовок `Authorization: Bearer <access_token>`, чтобы открыть рабочую редакцию. Публичный список скрывает неопубликованные записи. Для отсутствующей, удалённой или неопубликованной встречи публичное чтение возвращает `404`. Мутации, обработка и оригинал аудио требуют Bearer token.

```bash
curl -sS -X POST http://127.0.0.1:8000/v1/auth/login \
  -H 'Content-Type: application/json' --data '{"username":"admin","password":"<пароль>"}'
```

Ответ содержит `access_token`, `token_type: "bearer"` и `expires_in` в секундах. Сессия проверяется запросом `GET /v1/auth/me`. Для выхода удалите токен. Ротация пароля отзывает выданные токены.

## Маршруты

| Метод и путь | Доступ | Результат |
|---|---|---|
| `GET /health` | Все | `200`, liveness |
| `GET /ready` | Все | `200` при доступных SQLite и Qdrant, иначе `503` |
| `POST /v1/auth/login` | Все | `200`, JWT |
| `GET /v1/auth/me` | Admin | `200`, username |
| `POST /v1/meetings` | Admin | `202`, даёт meeting/job IDs |
| `GET /v1/meetings` | Все с `view` | `200`, список |
| `GET /v1/meetings/{id}` | Все с `view` | `200`, метаданные |
| `GET /v1/meetings/{id}/status`, `GET /v1/jobs/{id}` | Admin | `200`, состояния |
| `GET /v1/meetings/{id}/audio` | Admin | `200` или `206`, оригинал |
| `GET /v1/meetings/{id}/transcript`, `GET /v1/meetings/{id}/summary` | Все с `view` | `200`, `format=json|md` |
| `GET /v1/meetings/{id}/references`, `GET /v1/chunks/{id}` | Все с `view` | `200`, подтверждённые отсылки или фрагмент |
| `GET /v1/meetings/{id}/exports/{document_type}` | Все с `view` | `200`, `document_type=transcript|summary`, обязательный `format=pdf|docx|md` |
| `PATCH /v1/meetings/{id}` | Admin | `200`, новые метаданные черновика |
| `PATCH /v1/meetings/{id}/transcript`, `PATCH /v1/meetings/{id}/participants`, `PUT /v1/meetings/{id}/summary` | Admin | `200`, новая редакция |
| `POST /v1/meetings/{id}/retry`, `/regenerate-summary`, `/reindex` | Admin | `202`, задача |
| `POST /v1/meetings/{id}/publish` | Admin | `200`, опубликованные метаданные |
| `POST /v1/meetings/{id}/unpublish` | Admin | `204`, публичный доступ закрыт |
| `DELETE /v1/meetings/{id}?expected_revision=3` | Admin | `202`, задача очистки |

## Загрузка и ожидание

```bash
curl -sS http://127.0.0.1:8000/v1/meetings -H "Authorization: Bearer $ACCESS_TOKEN" \
  -F 'file=@approved.wav' -F 'title=Планирование' -F 'recorded_at=2026-12-01'
```

Multipart поддерживает `description`, `num_speakers`, `denoise` (по умолчанию `true`) и `language`, например `ru`. Клиент опрашивает `status_url` каждые 2–5 секунд. Пример ответа загрузки:

```json
{
  "meeting_id": "c77f4072-5e14-4b13-87b4-eb82d625c4e3",
  "job_id": "25bee2b1-657a-4ed1-baeb-e7b733ac61fd",
  "status": "QUEUED",
  "publication_status": "DRAFT",
  "status_url": "/v1/meetings/c77f4072-5e14-4b13-87b4-eb82d625c4e3/status"
}
```

Статус обработки меняется `QUEUED → PROCESSING → COMPLETED` или `FAILED`. Задача отдельно меняется `QUEUED → RUNNING → SUCCEEDED` или `FAILED`. При временной ошибке она снова становится `QUEUED`, а `available_at` показывает начало следующей попытки. В `TRANSCRIBING` прогресс может содержать `{"completed":4,"total":12,"unit":"audio_chunks"}`. Остальные этапы могут возвращать `progress: null`.

После `COMPLETED` прочитайте метаданные с `view=draft` и дождитесь `index_status: "READY"`. Администратор может прочитать промежуточную транскрипцию после ошибки Summary, если worker успел создать checkpoint. Публикация требует четыре готовых артефакта и завершённое индексирование.

## Фильтры и правки

Список принимает `q` по названию, `participant` по нормализованному имени, включительные `date_from` и `date_to` в формате `YYYY-MM-DD`, `limit` от 1 до 100 (по умолчанию 20) и `offset` от 0. Числовые даты, даты со временем и обратный диапазон возвращают `422`. Сортировка `recorded_at_desc` использует UUID для одинаковых дат. Пример ответа `{"items":[],"total":0,"limit":20,"offset":0}`. Фильтры `status` и `publication_status` доступны в `view=draft`.

Все операции записи принимают `expected_revision` из метаданных рабочего снимка. При `409` перечитайте черновик, покажите конфликт редактору и повторите осознанную правку. Примеры тел:

| Операция | JSON |
|---|---|
| Метаданные | `{"expected_revision":2,"title":"Новое название","recorded_at":"2026-12-01","description":null}` |
| Реплики | `{"expected_revision":2,"turns":[{"id":"<turn UUID>","text":"Исправленная реплика."}]}` |
| Участники | `{"expected_revision":2,"participants":[{"speaker_id":"SPEAKER_00","name":"Анна"}]}` |
| Summary | `{"expected_revision":2,"short_summary":"Итог","detailed_summary":"Подробности","decisions":["Утвердили план"],"action_items":[{"task":"Обновить план","owner":null,"deadline":null}]}` |
| Regenerate | `{"expected_revision":2,"confirm_overwrite":true}` |
| Publish | `{"expected_revision":2,"confirm_stale_summary":true}` |

Имя `null` оставляет у участника только speaker label. Исправление реплики или участника ставит `summary_stale: true`, сохраняя текст Summary. Обновите Summary вручную, запустите подтверждённую регенерацию или явно примите текущий текст при публикации. Предыдущий публичный снимок остаётся доступен, пока новый не опубликован. В запросах retry, reindex и unpublish достаточно `expected_revision`.

## Документы, ссылки и ошибки

`transcript` содержит `turns` со стабильным `id`, `speaker_id`, nullable `speaker_name`, `start`, `end`, `overlap` и текстом. `timestamp_level` отмечает `word`, `segment` или `mixed`. `summary` содержит структурированные секции, nullable owner и deadline для задач и необязательный `suggested_title`. Публичный заголовок встречи хранится в `title`.

`references` связывает `source.turn_id` и точную `source.mention` с `target`. Покажите `target.meeting_title`, `recorded_at`, `source_type` и раскрываемый `target.text`. Для транскрипции доступны `target.turn_id`, границы символов и время, для Summary — `section_key` и nullable время. Запрашивайте `/v1/chunks/{chunk_id}` для отдельного просмотра. `target.url` — предполагаемый относительный frontend-маршрут. Используйте идентификаторы для навигации. Показатель `score` — косинусное сходство, а не вероятность. Ответ для черновика может включать `unresolved_mentions`.

Экспорты имеют соответствующий MIME и `Content-Disposition` с UTF-8 именем. Для cross-origin загрузки разрешите origin фронтенда через `CORS_ALLOWED_ORIGINS`. Заголовок `Content-Disposition` доступен JavaScript. Кеш HTTP для `/v1` отключён. Серверный кеш экспорта обновляется при изменении редакции или доступных ссылок.

Ошибки используют форму `{"error":{"code":"conflict","message":"The draft revision changed","request_id":"<UUID>"}}`. В `422` поле `details` может содержать элементы `field` и `type`. Заголовок `X-Request-ID` подходит для поиска ошибки в логах.

| HTTP | Смысл |
|---|---|
| 400, 422 | Не разбирается тело или нарушена схема |
| 401, 403 | Нужен валидный токен или разрешённое представление |
| 404 | Ресурс отсутствует или скрыт от читателя |
| 409 | Конфликт редакции/задачи, документы или индекс ещё не готовы |
| 413, 415 | Превышен размер тела или аудио не прошло проверку |
| 429 | Ограничение входа или очередь заполнена |
| 500, 503 | Внутренний сбой или зависимость временно недоступна |
