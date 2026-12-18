# WebRTC AI Transcript

Локальное веб-демо видеозвонка двух участников: WebRTC-медиа через FastAPI + aiortc, live-транскрипция русской речи на GigaAM-v4 MLX, live-редакция персональных данных локальной LLM (LFM3 через llama.cpp), текстовый чат, OpenCV-маска «котик» и сохранение на диск только очищенного транскрипта.

> Проект рассчитан на локальный запуск на **macOS Apple Silicon** (MLX). Сервер по умолчанию слушает только `127.0.0.1`; это демо, а не production-сервис.

## Возможности

- **Видеозвонок 1-на-1** в браузере: аудио и видео ретранслируются через сервер (aiortc), без TLS и внешних сервисов.
- **Live-транскрипция (русский)**: GigaAM-v4 MLX в режиме нативного стриминга — interim-гипотезы во время речи и полноконтекстный финальный текст фразы.
- **Live-редакция ПДн**: финальные сегменты проходят через локальную LFM3-1.7B (llama.cpp); телефоны, email, карты, СНИЛС, паспорт, ИНН и числительные предмаскируются regex-ом ещё до LLM. ПДн заменяются на `****`.
- **Fail-closed сохранение**: в `transcripts/YYYY-MM-DD_HH-MM-SS.txt` попадает только очищенный и проверенный текст; сырое аудио и сырой транскрипт на диск не пишутся.
- **Чат** между участниками поверх WebSocket.
- **OpenCV-маска**: кошачьи ушки, носик и усы на лице; применяется к видео, которое видит собеседник. Включается/выключается кнопкой в интерфейсе.
- **Тёмный минималистичный UI** без сборки фронтенда.

## Архитектура

Подробные схемы и описание потоков данных — в [docs/architecture.md](docs/architecture.md).

```mermaid
flowchart LR
  subgraph Browser["Браузер (2 участника)"]
    UI["UI<br/>index.html + app.js"]
    Media["getUserMedia<br/>камера + микрофон"]
    RTC["RTCPeerConnection"]
    UI --> Media --> RTC
  end

  subgraph Server["FastAPI + uvicorn :8000"]
    WS["WebSocket /ws/{room}<br/>сигналинг и события"]
    Room["RoomManager / Room<br/>до 2 участников"]
    Peer["AudioPeer + RelayTrack<br/>aiortc"]
    ASR["StreamingTranscriber<br/>webrtcvad + GigaAM-v4 MLX"]
    Mask["CatEarsFilter<br/>OpenCV Haar"]
    Redact["redaction.py<br/>regex + LFM3"]
    Storage["storage.py<br/>атомарная запись .txt"]
  end

  subgraph Local["Локальные компоненты"]
    Llama["llama-server :8080<br/>LFM3-1.7B GGUF"]
    Disk["transcripts/*.txt"]
  end

  RTC <-->|"SDP / ICE"| WS
  WS <--> Room
  RTC <-->|"аудио + видео"| Peer
  Peer -->|"PCM 16 кГц mono"| ASR
  Peer -->|"video frame"| Mask
  ASR -->|"interim / segment"| Room
  Room -->|"live-редакция"| Redact
  Redact <-->|"HTTP /v1/chat/completions"| Llama
  Room -->|"финал звонка"| Redact
  Redact -->|"очищенный текст"| Storage --> Disk
  Room -->|"события"| WS
```

## Быстрый старт

Требования:

- macOS на Apple Silicon (для MLX);
- Python 3.13 (проект проверялся на 3.13);
- `git` для установки `gigaam-mlx` из GitHub;
- `llama.cpp` (`llama-server`) и локальная модель LFM3-1.7B в формате GGUF;
- доступ в интернет при первом запуске — `gigaam-mlx` скачает модель `aystream/GigaAM-v4-e2e-rnnt-mlx` в кэш Hugging Face.

### 1. Виртуальное окружение и зависимости

```bash
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Запуск llama.cpp server с LFM3

В отдельном терминале:

```bash
llama-server \
  --model /path/to/models/LFM3-1.7B-Q4_K_M.gguf \
  --host 127.0.0.1 \
  --port 8080 \
  --ctx-size 8192 \
  --n-gpu-layers 99 \
  --reasoning off \
  --no-reasoning-preserve \
  --jinja
```

Модель LFM3-1.7B Q4_K_M в репозиторий не входит. Проверить доступность сервера:

```bash
curl http://127.0.0.1:8080/v1/models
```

### 3. Запуск приложения

```bash
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

При старте в фоновом потоке прогревается GigaAM-v4 (около секунды после загрузки из кэша).

### 4. Использование

1. Откройте `http://127.0.0.1:8000` в двух вкладках (или в двух браузерах).
2. Введите одинаковое имя комнаты в обеих вкладках и разрешите доступ к камере и микрофону.
3. Говорите — в блоке «Транскрипт» появятся live-строки с ролями «Участник 1/2» и таймкодами; финальные реплики проходят редакцию ПДн.
4. Кнопка **«Маска: котик»** включает/выключает OpenCV-маску на вашем видео для собеседника.
5. Общайтесь в чате; кнопка **«Завершить звонок»** запускает финальную редакцию и сохранение файла.
6. Готовый файл появится в `transcripts/` (путь показывается в статусе).

## Конфигурация

Названия переменных окружения — `app/config.py`:

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `GIGAAM_MODEL_TYPE` | `rnnt` | Тип модели GigaAM (`rnnt` / `ctc` и т.п., зависит от `gigaam-mlx`) |
| `GIGAAM_CONTEXT_MS` | `320` | Окно partial-транскрибации GigaAM, мс (160 / 320 / 640) |
| `LLAMA_SERVER_URL` | `http://127.0.0.1:8080` | Адрес llama.cpp server |
| `LLAMA_MODEL` | `lfm3-1.7b` | Имя модели в запросе `/v1/chat/completions` |
| `LLAMA_TIMEOUT_SECONDS` | `180` | Таймаут запроса к LLM, с |
| `TRANSCRIPTS_DIR` | `transcripts` | Каталог для очищенных транскриптов |
| `VAD_SILENCE_MS` | `600` | Пауза, закрывающая фразу, мс |
| `MAX_UTTERANCE_SECONDS` | `20` | Максимальная длина одной фразы, с |
| `VIDEO_FILTER` | `cat` | Маска по умолчанию: `cat` или `none` / `off` / `0` |
| `HOST` | `127.0.0.1` | Адрес прослушивания uvicorn |
| `PORT` | `8000` | Порт uvicorn |

Пример запуска без маски по умолчанию:

```bash
VIDEO_FILTER=none uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## Структура проекта

```text
app/
  config.py         настройки из env
  main.py           FastAPI, HTTP, WebSocket, прогрев GigaAM
  rooms.py          RoomManager, Room, участники, жизненный цикл звонка
  webrtc.py         aiortc: RTCPeerConnection, RelayTrack, ресемплинг аудио
  transcription.py  VAD-нарезка, GigaAM-v4 MLX streaming + full-context
  redaction.py      премаскировка, LFM3, проверки и fallback'и, рендер строк
  video_filters.py  OpenCV CatEarsFilter (Haar + отрисовка маски)
  storage.py        атомарная запись транскрипта
static/
  index.html        разметка UI
  app.js            WebRTC-клиент, WebSocket, чат, маска, транскрипт
  style.css         тёмная тема
docs/
  architecture.md   схемы и подробное описание архитектуры
requirements.txt
```

## Приватность и ограничения

- **Сырые данные не сохраняются**: аудио/видео не пишутся на диск; сырой транскрипт живёт только в памяти сервера и DOM участников и очищается при завершении звонка.
- **Только очищенный текст**: в `transcripts/` пишется результат после проверки `find_unredacted`; при недоступности LLM или ошибке финальной редакции файл не создаётся (`call_error: redaction_failed`).
- **Live-редакция**: при ошибке формата LLM live-сегмент заменяется на `[текст скрыт: редакция ПДн недоступна]`, а при финальной редакции строка-проблема заменяется на `****`; недоступность llama.cpp всегда приводит к отказу от сохранения.
- **Маска** накладывается на ретранслируемый видеопоток: её видит собеседник, локальное превью в углу остаётся без маски.
- **Демо**: нет авторизации, TLS, истории звонков, комнат больше двух участников, продакшн-развёртывания. Не выставляйте сервер в публичную сеть без дополнительной защиты.
- **Автотестов нет** (по требованию заказчика); проверка выполняется ручным/E2E-прогоном.

## Документация

- [docs/architecture.md](docs/architecture.md) — компонентная схема, диаграмма последовательности звонка, конвейеры транскрипции и редакции ПДн, протокол WebSocket, отказоустойчивость и конкурентность.
