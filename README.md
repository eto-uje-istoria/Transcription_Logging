# Протоколы встреч

FastAPI-сервис принимает аудио, создаёт транскрипцию с репликами и именами спикеров, готовит структурированный Summary и связывает отсылки к прошлым встречам с подтверждёнными фрагментами. Администратор редактирует черновики и публикует согласованные редакции. Читатели без аккаунтов могут искать опубликованные встречи и скачивать документы в PDF, DOCX и Markdown.

Сервис использует Python 3.11, FastAPI, SQLite с Alembic, локальный постоянный том, Qdrant и один worker. FFmpeg готовит canonical audio. Pyannote Community-1 работает на CPU. PolzaAI выполняет STT, LLM-обработку и эмбеддинги.

## Запуск

Скопируйте `.env.example` в `.env` и заполните `ADMIN_PASSWORD`, `JWT_SECRET`, `POLZA_API_KEY` и `HF_TOKEN`. Примите условия модели [Hugging Face Community-1](https://huggingface.co/pyannote/speaker-diarization-community-1).

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f worker
```

Один `compose.yaml` запускает API, worker, Qdrant и одноразовый init. API доступен только на loopback, по умолчанию Swagger открывается на [localhost:8000/docs](http://localhost:8000/docs). Данные и кеш модели хранятся в именованных томах. `docker compose down` останавливает сервис с сохранением данных. Команда `docker compose down -v` удаляет тома.

## Рабочий сценарий

1. Войдите через `POST /v1/auth/login`.
2. Отправьте аудио, `title` и фактическую дату записи `recorded_at` через `POST /v1/meetings`. В ответе `202` вернутся идентификаторы встречи и задачи.
3. Опрашивайте статус. После обработки откройте транскрипцию и Summary с `view=draft`. При необходимости поправьте текст или имена через Admin API.
4. Когда индекс готов, опубликуйте редакцию через `POST /v1/meetings/{id}/publish`.
5. Откройте публикацию через `GET /v1/meetings/{id}` или скачайте отдельный документ через `GET /v1/meetings/{id}/exports/{document_type}`.

Старый `/v1/transcriptions` снят. Исторические результаты с обязательными метаданными доступны для импорта в черновик. Инструкции, примеры curl, типы и статусы описаны в [REST-контракте](docs/FRONTEND_API.md).

Polza получает аудио, текст и необходимые фрагменты встреч. Hugging Face используется для скачивания модели. Согласуйте внешнюю обработку конфиденциальных записей с владельцем данных. Опубликованные материалы доступны без входа на этом компьютере. Черновики, оригиналы аудио и операции изменения доступны администратору.

## Проверки и документы

```bash
python -m compileall app alembic
python -m pytest -q
python -m ruff check app tests alembic
python -m ruff format --check app tests alembic
python -m mypy
```

Регрессионные тесты используют синтетические данные, реальный Qdrant для интеграционных случаев и имитацию платных ML-вызовов. Отдельный Compose-прогон проверяет Polza и Community-1 на коротких синтетических записях. Результаты и пропуски перечислены в [отчёте о проверках](TEST_REPORT.md), ход приёмки — в [PROGRESS.md](PROGRESS.md).

- [Архитектура и согласованность](docs/ARCHITECTURE.md)
- [REST и интеграция фронтенда](docs/FRONTEND_API.md)
- [Развёртывание, резервные копии и восстановление](docs/DEPLOYMENT.md)
- [Разработка, тесты и обслуживание](docs/DEVELOPMENT.md)
- [Аудит исходного состояния](docs/BASELINE.md)
