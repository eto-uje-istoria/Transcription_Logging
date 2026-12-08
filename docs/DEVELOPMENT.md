# Разработка

## Окружение

Установите Python 3.11, FFmpeg/FFprobe и шрифты. На Linux и Windows устанавливайте CPU PyTorch первым:

```bash
python -m venv .venv
# Активируйте .venv в текущей оболочке.
python -m pip install -r requirements-worker-cpu.txt
python -m pip install -r requirements.txt -r requirements-worker.txt -r requirements-dev.txt
python -m pip check
```

Для отдельного HTTP-процесса достаточно `requirements.txt`. Секреты и параметры документированы в `.env.example`. `python -m app.admin init` применяет миграции, затем можно поднять `python -m uvicorn app.main:app` и `python -m app.worker` в разных терминалах. Для рабочих проверок используйте временный `DATA_DIR`; тесты создают свои каталоги и базы.

## Тесты и качество

```bash
python -m compileall app alembic
python -m pytest -q
python -m ruff check app tests alembic
python -m ruff format --check app tests alembic
python -m mypy
docker compose --env-file .env.example --profile test config -q
docker compose -p meetings-test --profile test run --build --rm tests
```

По умолчанию внешние платные API не вызываются. Тесты с меткой `integration` могут требовать локальные FFprobe и Qdrant. Для Qdrant укажите `QDRANT_TEST_URL` отдельного тестового экземпляра или `QDRANT_TEST_EXECUTABLE` для запуска временного процесса. Тесты используют случайное имя коллекции. Для PDF на хосте задайте `PDF_FONT_REGULAR` и `PDF_FONT_BOLD`, если пути отличаются от контейнера.

Остальные live-проверки запускаются после явного выбора платных операций и разрешённой записи:

```bash
RUN_POLZA_TEXT_SMOKE=1 python -m pytest -q -m live -k structured_summary
RUN_POLZA_AUDIO_SMOKE=1 APPROVED_TEST_AUDIO=/path/to/approved-synthetic.wav \
  python -m pytest -q -m live -k approved_audio
```

Проверка аудио отправляет разрешённый синтетический фрагмент в Polza. HF нужен для загрузки Community-1. Для Windows используйте соответствующий синтаксис переменных среды текущей оболочки. Отдельно записывайте измеренное время, peak RAM и версию платформы при Docker/live smoke.

Для сквозной проверки поднимите отдельный Compose project с собственными томами, отдельным администратором и портом на loopback. Укажите в `ACCEPTANCE_AUDIO_DIR` каталог двух коротких русскоязычных синтетических WAV. В `earlier.wav` должно быть однозначное решение, в `later.wav` — явная отсылка к этому решению. Тест использует тему резервного копирования и проверяет реальный RAG, актуальность опубликованной редакции, ACL и все шесть экспортов. `ACCEPTANCE_AUTH_FILE` указывает на локальный файл окружения тестового администратора.

```bash
RUN_COMPOSE_ACCEPTANCE=1 ACCEPTANCE_API_URL=http://127.0.0.1:18090 \
  ACCEPTANCE_AUDIO_DIR=tmp/acceptance ACCEPTANCE_AUTH_FILE=tmp/acceptance/stack.env \
  python -m pytest -qs tests/test_live_stack.py
```

Для продолжения после неполного прогона `ACCEPTANCE_REUSE_EARLIER_ID` принимает UUID ранее обработанной синтетической встречи. Тест проверит оригинал по байтам перед использованием. Итоговый `acceptance-state.json` в каталоге образцов хранит тестовые идентификаторы и контрольные суммы для проверок перезапуска и восстановления. Публикация возможна после завершения индексации, даже если исходный `PROCESS_MEETING` уже завершён.

## Работа с кодом и данными

Документация проекта на русском, код и docstrings на английском. Используйте поясняющие docstrings Google-style там, где есть сложные аргументы или побочные эффекты. Комментируйте инварианты lease/fencing, дат, источников доказательств и атомарного переключения редакций. Конфигурация Ruff и mypy находится в `pyproject.toml`.

API, worker и storage используют общие типизированные документы. Чтобы изменить prompt, правьте XML в `app/prompts/`, обновляйте модель ответа и тесты placeholders/evidence. Для изменения модели проверьте Polza ID, лимиты и размерность. Несовместимое пространство векторов требует `app.operations rebuild-index --confirm`.

При изменении ORM создай новую Alembic migration, проверь чистый upgrade, upgrade существующей базы и `python -m alembic check` на тестовой БД. Не используй `create_all()` в startup.

Импорт старого `data/<legacy_id>/input` и `output/result.json` с готовым Summary сначала выполняется без изменений:

```bash
python -m app.operations import-legacy data/<legacy_id> --title "Планирование" --recorded-at 2026-12-01
# После сверки метаданных добавьте --confirm.
```

Исходник остаётся на месте, новая запись создаётся черновиком. Исторические имена без проверяемой evidence оставляются для ручной правки. Исторические отсылки превращаются в anchors только при точном совпадении цитаты и времени.

Для диагностики очереди используйте `python -m app.operations status`, запросы Admin status/jobs и структурированные логи. `python -m app.operations prune` показывает число временных файлов и неактивных редакций старше двух дней. `--apply` удаляет их после остановки API и worker. Оригиналы аудио защищены. Сгенерированные экспорты можно пересоздать. [Архитектура](ARCHITECTURE.md), [план и журнал](../IMPLEMENTATION_PLAN.md)
