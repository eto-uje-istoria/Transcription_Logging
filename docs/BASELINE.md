# Аудит исходного состояния

Проверка от 8 декабря 2026 года выполнена в Windows на Python 3.11.15 из локального окружения Conda. В рабочей папке отсутствует `.git`, поэтому история, изменения относительно коммита и внешние потребители API не проверены.

| Граница | Исходный контракт | Точки риска и повторного использования |
|---|---|---|
| FastAPI → пайплайн | Multipart `POST /v1/transcriptions` ждёт обработки в threadpool; `GET /v1/transcriptions/{id}` читает `result.json` | Нет авторизации и публичной редакции; обработчик возвращает исключения и диагностику; слишком большой upload оставляет partial file. |
| Аудио → STT | FFmpeg создаёт 16 кГц mono PCM; Pyannote работает на полной записи; STT получает silence-aware чанки до 180 с | Сохранить canonical timeline, overlap и алгоритм выбора границы. Добавить timeout, валидацию и checkpoint. |
| STT → реплики | Polza Whisper `verbose_json`, word timestamps и fallback к segments; aligner выбирает exclusive speaker | Проверять конечность и границы времени; явно сохранить смешанный уровень и стабильные turn IDs. |
| Реплики → протокол | Имена из начального окна 120 с; Summary через XML и map/reduce | Исключения скрываются; цитаты и схема не валидируются; synthesis не ограничен. Переиспользовать XML и многоэтапное суммирование. |
| Документы | `data/<legacy_id>/input`, `output/result.json`, `transcript.md`, опциональный Summary и raw STT | Поля title/recorded_at для встречи не гарантированы. Импорт должен требовать явные метаданные и создавать черновик. |

Проверка формата на синтетической реплике подтверждает JSON и Markdown, идентификатор спикера, уровень timestamps и структуру решений. Исходный XML prompt проходит отдельный тест. Live-вызовов и отправки аудио не было.

Старый маршрут встречается в исходном коде и примерах README. После перехода на защищённый API встреч его нужно убрать. При отсутствии зарегистрированных потребителей адаптер не запланирован. Исторические результаты будут импортироваться отдельно.

## Контракты провайдеров

- Polza публикует OpenAI-совместимый base URL и отдельные маршруты для Whisper, чата и эмбеддингов. Сохранены исходные идентификаторы Whisper и Qwen. Указанные на странице Qwen значения контекста расходятся, поэтому сохраняется более консервативный локальный лимит. [Polza API](https://polza.ai/docs/api-reference/introduction), [Whisper 1](https://polza.ai/models/openai/whisper-1), [Qwen3.8 27B](https://polza.ai/models/qwen/qwen3.8-27b)
- Модель `openai/text-embedding-3-large` есть в каталоге Polza с контекстом 8K. OpenAI документирует 3072 компоненты по умолчанию. Фактическую размерность, форму batch-ответа и timestamps Polza должен подтвердить opt-in smoke-тест. [Модель Polza](https://polza.ai/models/openai/text-embedding-3-large), [Embeddings API Polza](https://polza.ai/docs/api-reference/embeddings/create), [Документация OpenAI](https://developers.openai.com/api/docs/guides/embeddings)
- Pyannote 4.x документирует `token=`, regular и exclusive timelines для Community-1. Импорт текущего адаптера прошёл на Pyannote 4.0.7. Полная совместимость CPU wheels и inference модели остаётся предметом Docker и HF smoke-тестов. [История pyannote.audio](https://github.com/pyannote/pyannote-audio/blob/main/CHANGELOG.md), [Модель Community-1](https://huggingface.co/pyannote/speaker-diarization-community-1)
