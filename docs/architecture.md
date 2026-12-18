# Архитектура WebRTC AI Transcript

Документ описывает текущую реализацию проекта. Схемы выполнены в Mermaid и рендерятся на GitHub (и в других Markdown-просмотрщиках с поддержкой Mermaid).

## 1. Цели и границы

Локальное демо для двух участников:

- браузеры обмениваются аудио и видео через WebRTC-сервер на FastAPI + aiortc;
- сервер в реальном времени транскрибирует речь на русском (GigaAM-v4 MLX), отдаёт interim-гипотезы и финальные сегменты;
- финальные сегменты и итоговый транскрипт редактируются локальной LLM (LFM3-1.7B через llama.cpp): персональные данные заменяются на `****`;
- в файл `transcripts/YYYY-MM-DD_HH-MM-SS.txt` сохраняется только очищенный текст (fail-closed);
- доступны текстовый чат и OpenCV-маска «котик» на видео, отправляемом собеседнику.

Вне рамок демо: авторизация, TLS, комнаты больше двух участников, история звонков, горизонтальное масштабирование, production-развёртывание.

## 2. Компонентная схема

```mermaid
flowchart LR
  subgraph BrowserA["Браузер — Участник 1"]
    UIA["UI<br/>index.html + app.js"]
    MediaA["getUserMedia<br/>камера + микрофон"]
    RTCA["RTCPeerConnection"]
    UIA --> MediaA --> RTCA
  end

  subgraph BrowserB["Браузер — Участник 2"]
    UIB["UI<br/>index.html + app.js"]
    MediaB["getUserMedia<br/>камера + микрофон"]
    RTCB["RTCPeerConnection"]
    UIB --> MediaB --> RTCB
  end

  subgraph Server["FastAPI + uvicorn (127.0.0.1:8000)"]
    WS["WebSocket /ws/{room}<br/>сигналинг и события"]
    Room["RoomManager / Room<br/>до 2 участников"]
    PeerA["AudioPeer (P1)<br/>RelayTrack audio/video"]
    PeerB["AudioPeer (P2)<br/>RelayTrack audio/video"]
    ASR["StreamingTranscriber ×2<br/>webrtcvad + GigaAM-v4 MLX"]
    Mask["CatEarsFilter ×2<br/>OpenCV Haar"]
    Redact["redaction.py<br/>premask + LFM3 + проверки"]
    Storage["storage.py<br/>атомарная запись"]
  end

  subgraph Local["Локальные компоненты"]
    Llama["llama-server<br/>LFM3-1.7B GGUF :8080"]
    Disk["transcripts/*.txt"]
  end

  UIA <-->|"WebSocket"| WS
  UIB <-->|"WebSocket"| WS
  WS <--> Room

  RTCA <-->|"SDP / ICE"| WS
  RTCB <-->|"SDP / ICE"| WS
  RTCA <-->|"RTP audio/video"| PeerA
  RTCB <-->|"RTP audio/video"| PeerB

  PeerA -->|"аудио P1: PCM 16 кГц mono"| ASR
  PeerB -->|"аудио P2: PCM 16 кГц mono"| ASR
  PeerA -->|"видео P1"| Mask
  PeerB -->|"видео P2"| Mask
  ASR -->|"interim и финальные сегменты"| Room
  Room -->|"live-редакция сегментов"| Redact
  Redact <-->|"HTTP /v1/chat/completions"| Llama
  Room -->|"финальная редакция"| Redact
  Redact -->|"очищенный текст"| Storage --> Disk
  Room -->|"события"| WS

  Mask -->|"видео P1 с маской"| PeerB
  Mask -->|"видео P2 с маской"| PeerA
  PeerA -->|"аудио P1"| PeerB
  PeerB -->|"аудио P2"| PeerA
```

### Ответственность модулей

| Модуль | Ответственность |
|---|---|
| `app/config.py` | `Settings` из переменных окружения: GigaAM, llama.cpp, VAD, лимиты фраз, каталог транскриптов, маска, host/port |
| `app/main.py` | FastAPI-приложение, раздача `/` и `/static`, WebSocket `/ws/{room_name}`, обработка `offer` / `chat_message` / `set_filter` / `hangup`, прогрев GigaAM в lifespan |
| `app/rooms.py` | `RoomManager`, `Room`, `Participant`; роли 1/2, лимит 2 участника, ретрансляция медиа, live-редакция, завершение звонка, сортировка сегментов, сохранение |
| `app/webrtc.py` | `AudioPeer` (один `RTCPeerConnection` на участника), `RelayTrack` для аудио и видео, ресемплинг входящего аудио в s16 mono 16 кГц, ожидание ICE gathering |
| `app/transcription.py` | `StreamingTranscriber`: webrtcvad, нарезка фраз, очередь partial/final задач, нативный стриминг GigaAM (`create_stream` / `transcribe_partial`) и полноконтекстная финальная расшифровка |
| `app/redaction.py` | `premask_text`, `find_unredacted`, промпт и вызов LFM3, выбор кандидата, fallback'и, `redact_text`, `redact_transcript`, `render_transcript` |
| `app/video_filters.py` | `CatEarsFilter`: детекция лица Haar-каскадом, отрисовка ушей, носа и усов, сохранение `pts`/`time_base` |
| `app/storage.py` | Имя файла по времени начала звонка, атомарная запись через `.tmp` + `os.replace` |
| `static/index.html`, `app.js`, `style.css` | UI без сборки: WebRTC-клиент, WebSocket-события, чат, транскрипт, кнопки микрофона, маски и завершения звонка |

## 3. Последовательность звонка

```mermaid
sequenceDiagram
    participant A as Браузер A (Участник 1)
    participant B as Браузер B (Участник 2)
    participant S as FastAPI / Room
    participant W as AudioPeer (aiortc)
    participant G as GigaAM-v4 MLX
    participant L as llama.cpp (LFM3)
    participant F as transcripts/

    A->>S: WebSocket /ws/{room}
    S-->>A: joined {speaker: 1, filter: "cat"}
    A->>S: offer {sdp} (после ICE gathering complete)
    S->>W: setRemoteDescription, addTrack(relay audio/video)
    W-->>A: answer {sdp}

    B->>S: WebSocket /ws/{room}
    S-->>B: joined {speaker: 2, filter: "cat"}
    S-->>A: peer_joined {speaker: 2}
    B->>S: offer {sdp}
    W-->>B: answer {sdp}
    Note over S: start_call() — создаются два StreamingTranscriber и live-цикл

    A->>W: RTP audio + video
    W->>G: PCM 16 кГц mono, VAD-фреймы 30 мс
    G-->>S: transcript_interim (partial, premask_text)
    S-->>A: transcript_interim
    S-->>B: transcript_interim

    G-->>S: финальный сегмент (полный контекст фразы)
    S->>L: redact_text для live-сегмента
    L-->>S: текст с **** (или fallback)
    S-->>A: transcript_segment
    S-->>B: transcript_segment

    W->>S: video frame
    S->>S: CatEarsFilter.apply, если filter == "cat"
    S->>B: video_relay.push (видео A с маской)

    A->>S: hangup / закрытие WebSocket
    S->>W: close()
    S->>G: finish() — финализация открытых фраз
    S->>S: сортировка сегментов и render_transcript
    S->>L: redact_transcript (по строкам, concurrency 4)
    L-->>S: очищенный текст
    S->>F: write_transcript (tmp + os.replace)
    S-->>A: call_saved {path}
    S-->>B: call_saved {path}
```

### Сигналинг и ICE

- Trickle ICE не используется: браузер ждёт `iceGatheringState === "complete"` (таймаут клиента 3 с) и отправляет offer с готовыми кандидатами.
- Сервер после `setLocalDescription` ждёт завершения сбора кандидатов (таймаут 5 с) и отправляет answer.
- Пока в комнате один участник, медиа не передаётся; при подключении второго вызывается `Room.start_call()`.
- Третий участник получает `room_full` и закрытие WebSocket.

## 4. Конвейер аудио и транскрипции

```mermaid
flowchart TD
  Mic["Микрофон браузера<br/>RTP Opus 48 кГц"] --> Track["aiortc: track.recv()"]
  Track --> Resample["AudioResampler<br/>s16, mono, 16 кГц"]
  Resample --> Feed["StreamingTranscriber.feed()"]
  Feed --> VAD["webrtcvad.Vad(2)<br/>фреймы 30 мс"]
  VAD -->|"речь"| Utt["Буфер utterance<br/>до MAX_UTTERANCE_SECONDS (20 с)"]
  VAD -->|"тишина VAD_SILENCE_MS (600 мс)"| Finalize["Финализация utterance"]
  VAD -->|"начало речи"| UtteranceId["Новый utterance_id"]

  Utt -->|"каждые GIGAAM_CONTEXT_MS (320 мс)"| PartialQ["Очередь partial-задач"]
  PartialQ --> WorkerP["Фоновый поток участника"]
  WorkerP --> PartialASR["GigaAM stream.transcribe_partial()"]
  PartialASR --> Interim["on_interim: committed = текст<br/>premask_text"]
  Interim --> InterimWS["WS: transcript_interim"]

  Utt --> Finalize
  Finalize -->|"речь < 300 мс — отбросить"| Drop["Пропуск"]
  Finalize -->|"речь >= 300 мс"| FinalQ["Очередь final-задачи"]
  FinalQ --> WorkerF["Фоновый поток участника"]
  WorkerF --> FullASR["GigaAM full-context:<br/>encode + decode_with_timestamps"]
  FullASR --> Filter{"is_hallucination?"}
  Filter -->|"да"| DropHall["Пропуск"]
  Filter -->|"нет"| Segment["Segment(speaker, start, end,<br/>text, utterance_id)"]
  Segment --> LiveQueue["Room._live_queue"]
  LiveQueue --> LiveRedact["redact_text (LFM3)"]
  LiveRedact --> FinalWS["WS: transcript_segment"]
```

Особенности:

- **VAD**: `webrtcvad.Vad(2)`, фрейм 30 мс = 480 сэмплов = 960 байт PCM s16.
- **Границы фразы**: пауза `VAD_SILENCE_MS` (600 мс) или принудительный предел `MAX_UTTERANCE_SECONDS` (20 с); слишком короткие фрагменты (< 300 мс речи) отбрасываются.
- **Абсолютные таймкоды**: отсчёт от создания `StreamingTranscriber` с учётом момента первого аудиофрейма (`start_offset_seconds`).
- **Interim**: на каждый новый utterance создаётся отдельный `stream = model.create_stream(tokenizer, future_context_ms=...)`; partial-чанки подаются в `transcribe_partial()` и накапливаются в `self._stream_text`. В UI приходит `committed` (текст) и пустой `tail`.
- **Финал**: полный буфер фразы расшифровывается `encode` + `decode_with_timestamps`; это устраняет обрывы фразы на 5-секундном лимите и даёт более точный текст.
- **Галлюцинации**: `HALLUCINATION_RE` отбрасывает типовые «Редактор субтитров…», «Корректор…», «Спасибо за просмотр…» и т.п.
- **Конкурентность**: на каждого участника — свой фоновый поток и очередь; глобальный `_GIGAAM_LOCK` сериализует доступ к MLX-модели и stream-объектам. Interim-колбэки из потока возвращаются в event loop через `loop.call_soon_threadsafe`.

### Завершение звонка

1. `hangup`, закрытие вкладки или обрыв WebSocket любого участника → `RoomManager.leave()` → `Room.end_call()`.
2. WebRTC-соединения закрываются, live-цикл редакции останавливается.
3. Для каждого участника вызывается `StreamingTranscriber.finish()`: открытая фраза финализируется, очередь дожидается, потоки завершаются.
4. Сегменты собираются, сортируются по `start` и рендерятся `render_transcript()` в строки `[ЧЧ:ММ:СС] Участник N: текст`.
5. Итоговый текст редактируется `redact_transcript()`.
6. При успехе файл атомарно пишется в `transcripts/` и участники получают `call_saved`; иначе — `call_error` / `no_speech`.

## 5. Редакция персональных данных

```mermaid
flowchart TD
  In["Текст сегмента / строка транскрипта"] --> Pre["premask_text:<br/>email, карты, СНИЛС, паспорт, ИНН,<br/>телефоны, числительные → ****"]
  Pre --> HasAlnum{"Есть буквы/цифры?"}
  HasAlnum -->|"нет"| ReturnPrepared["Вернуть prepared"]
  HasAlnum -->|"да"| LLM["POST /v1/chat/completions<br/>LFM3, temperature=0"]
  LLM -->|"HTTP/сеть/таймаут"| Unavailable["RedactionUnavailableError"]
  LLM --> Clean["_clean_reasoning + _strip_preambles"]
  Clean --> Lines["Разбор строк ответа"]
  Lines --> TooMany{"Слишком много строк?"}
  TooMany -->|"да"| FormatErr["RedactionFormatError"]
  TooMany -->|"нет"| Candidates["Фильтр пояснений модели<br/>+ выбор ближайшей строки (difflib)"]
  Candidates --> LengthCheck{"Длина в пределах?"}
  LengthCheck -->|"нет"| FormatErr
  LengthCheck -->|"да"| Leftover{"find_unredacted?"}
  Leftover -->|"остались ПДн"| FormatErr
  Leftover -->|"чисто"| Done["Очищенный текст"]

  Unavailable -->|"live"| LivePlaceholder["[текст скрыт: редакция ПДн недоступна]"]
  Unavailable -->|"финал"| CallError["call_error: redaction_failed<br/>файл не создаётся"]
  FormatErr -->|"live"| LivePlaceholder
  FormatErr -->|"финал, per-line"| LineFallback["Строка заменяется на ****"]
```

Правила:

- **Regex-предмаскировка** (`premask_text`) снимает основную нагрузку с маленькой LLM: email, банковские карты, СНИЛС, паспорт, ИНН, телефоны (включая разрядные варианты и числительные), повторяющиеся числовые последовательности.
- **LLM-запрос**: один пользовательский промпт с коротким few-shot примером, `temperature=0`, `max_tokens=512`; модель должна вернуть только отредактированный текст.
- **Постобработка**: удаление `<think>…</think>`, преамбул («Вот отредактированный текст:», «Результат:»), отбрасывание строк-пояснений («Текст не предоставлен…», «Невозможно выполнить…»), ограничение числа строк, выбор кандидата с максимальным сходством к исходному тексту (для однострочных сегментов).
- **Проверка утечек**: `find_unredacted` ищет оставшиеся email/телефоны/карты/СНИЛС/паспорт/ИНН/последовательности; при находке — ошибка формата.
- **Обработка ошибок**:
  - `RedactionUnavailableError` (llama.cpp недоступен, HTTP-ошибка, таймаут) — live: заглушка; финал: `call_error` (`redaction_failed`), файл не создаётся (fail-closed);
  - `RedactionFormatError` (модель вернула пояснение/мусор, изменила число строк, остались ПДн) — live: заглушка; финал: проблемная строка заменяется на `****`, остальные сохраняются; финальная проверка всё равно проверяет весь результат.
- **Итоговая редакция**: `redact_transcript()` разбирает строки `[ЧЧ:ММ:СС] Участник N: текст`, редактирует их параллельно (семафор на 4) и собирает обратно; пустой список сегментов → `no_speech`, LLM не вызывается.

## 6. Видео и OpenCV-маска

```mermaid
flowchart LR
  Frame["av.VideoFrame от участника"] --> ToBGR["to_ndarray('bgr24')"]
  ToBGR --> Detect["Haar cascade frontalface<br/>каждые 2 кадра, масштаб 0.5"]
  Detect --> Found{"Лица найдены?"}
  Found -->|"нет"| Original["Вернуть исходный кадр"]
  Found -->|"да"| Draw["Отрисовка: ушки, розовый носик, усы"]
  Draw --> NewFrame["Новый VideoFrame<br/>pts и time_base сохранены"]
  NewFrame --> Relay["other.peer.video_relay.push()"]
  Original --> Relay
```

- Для каждого участника создаётся отдельный экземпляр `CatEarsFilter` (кэш найденных лиц не смешивается между потоками).
- Детекция выполняется на уменьшенной копии кадра раз в 2 кадра; при пропадании лица маска держится до 3 пропущенных детекций, затем сбрасывается.
- Координаты ушей, носа и усов вычисляются относительно bounding box лица; цвета и контуры рисуются с `cv2.LINE_AA`.
- Фильтр включается/выключается командой `set_filter`; по умолчанию включён (`VIDEO_FILTER=cat`). Маска применяется к потоку, который получает собеседник; локальное превью остаётся без маски.
- Если OpenCV/каскад недоступны или фильтр падает, кадр передаётся без изменений (ошибка логируется один раз, звонок не прерывается).

## 7. Протокол WebSocket

Эндпоинт: `ws://127.0.0.1:8000/ws/{room_name}`.

### Клиент → сервер

| Событие | Payload | Назначение |
|---|---|---|
| `offer` | `{type: "offer", sdp: string}` | SDP offer браузера с аудио- и видеотреками |
| `chat_message` | `{type: "chat_message", text: string}` | Сообщение чата (обрезается до 2000 символов, пустые игнорируются) |
| `set_filter` | `{type: "set_filter", filter: "cat" \| "none"}` | Включить/выключить OpenCV-маску для своего видео |
| `hangup` | `{type: "hangup"}` | Завершение звонка |

### Сервер → клиент

| Событие | Payload | Назначение |
|---|---|---|
| `joined` | `{type, speaker: 1 \| 2, filter: "cat" \| "none"}` | Роль участника и текущий фильтр |
| `answer` | `{type, sdp: string}` | SDP answer сервера |
| `peer_joined` | `{type, speaker: 1 \| 2}` | Собеседник подключился |
| `room_full` | `{type}` | В комнате уже два участника |
| `transcript_interim` | `{type, speaker, committed: string, tail: string, utterance_id: int}` | Промежуточная гипотеза; `committed` уже прошёл `premask_text`, `tail` сейчас пустой |
| `transcript_segment` | `{type, speaker, start: float, end: float, text: string, utterance_id: int}` | Финальный отредактированный сегмент |
| `chat_message` | `{type, speaker: 1 \| 2, text: string}` | Сообщение чата |
| `call_processing` | `{type}` | Началась финальная редакция транскрипта |
| `call_saved` | `{type, path: string}` | Файл сохранён |
| `call_error` | `{type, reason: string, message: string}` | Ошибка; `reason`: `redaction_failed`, `transcription_failed`, `save_failed`, `webrtc_failed` |
| `no_speech` | `{type}` | Речь не распознана, файл не создан |

## 8. Хранение и приватность

- **Файл**: `TRANSCRIPTS_DIR/YYYY-MM-DD_HH-MM-SS.txt`, имя по локальному времени начала звонка.
- **Формат строки**: `[ЧЧ:ММ:СС] Участник N: текст`.
- **Запись**: временный файл `.name.tmp` в том же каталоге → `os.replace()`; на диск попадает только результат, прошедший проверки.
- **Что не пишется на диск**: аудио, видео, сырой транскрипт, interim-гипотезы.
- **Память**: сырые сегменты хранятся в `StreamingTranscriber._segments` до конца звонка; live-транскрипт — в DOM и в `Room._live_queue`; после завершения комната удаляется из `RoomManager`.
- **Сеть**: сервер по умолчанию слушает `127.0.0.1`; внешние запросы только к локальному llama.cpp и (при первом запуске) к Hugging Face за моделью GigaAM.

## 9. Ошибки и отказоустойчивость

| Ситуация | Поведение |
|---|---|
| Нет доступа к камере/микрофону | Ошибка в UI, WebSocket не открывается |
| Третий участник | `room_full`, соединение закрывается |
| Ошибка обработки WebRTC `offer` | `call_error` с `reason: webrtc_failed` |
| Ошибка GigaAM на отдельном partial | Логируется, interim пропускается, звонок продолжается |
| Ошибка GigaAM на финальном сегменте | `failed_chunks += 1`, сегмент пропускается; если сегментов нет и были ошибки — `call_error` (`transcription_failed`), иначе `no_speech` |
| Речи не было | `no_speech`, LLM не вызывается, файл не создаётся |
| LLM недоступен / таймаут / HTTP-ошибка | Live: `[текст скрыт: редакция ПДн недоступна]`; финал: `call_error` (`redaction_failed`), файл не создаётся |
| LLM вернул пояснение/мусор/лишние строки | Live: заглушка; финал: строка заменяется на `****`; итоговая проверка утечек всё равно выполняется |
| Ошибка записи файла | `call_error` (`save_failed`) |
| Обрыв WebSocket / закрытие вкладки | Штатное завершение звонка для обоих участников |
| Ошибка OpenCV-фильтра | Кадр передаётся без маски, звонок продолжается |

## 10. Конкурентность и производительность

- **Event loop asyncio**: WebSocket-соединения, aiortc-треки, live-редакция, HTTP-запросы к LLM (`httpx.AsyncClient`), запись файла.
- **Потоки транскриберов**: по одному daemon-потоку на участника (`transcriber-1`, `transcriber-2`) с очередью `_Job`; MLX-вызовы сериализованы глобальным `_GIGAAM_LOCK`.
- **Прогрев**: в `lifespan` FastAPI запускается фоновый поток `warm_up_gigaam()`, чтобы первый звонок не ждал загрузку модели.
- **Видео**: `CatEarsFilter` работает синхронно в event loop; детекция раз в 2 кадра на половинном разрешении (на тестовом кадре 512×512 — около 1.2 мс на кадр). При переполнении очереди `RelayTrack` для видео вытесняется самый старый кадр, для аудио — кадр отбрасывается с предупреждением.
- **LLM**: live-редакция — последовательный цикл по очереди сегментов; финальная редакция — `asyncio.gather` с семафором на 4 параллельных строки.

## 11. Запуск и проверка

```bash
# 1. llama.cpp server с LFM3-1.7B (отдельный терминал)
llama-server --model /path/to/LFM3-1.7B-Q4_K_M.gguf \
  --host 127.0.0.1 --port 8080 --ctx-size 8192 --n-gpu-layers 99 \
  --reasoning off --no-reasoning-preserve --jinja

# 2. Приложение
source .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Ручной сценарий проверки:

1. Открыть две вкладки `http://127.0.0.1:8000`, войти в одну комнату.
2. Проверить видео собеседника с кошачьими ушками (и переключение кнопкой «Маска: котик»).
3. Произнести фразу с ФИО/телефоном: увидеть interim-обновления, затем финальную строку с `****`.
4. Отправить сообщение в чат.
5. Завершить звонок: убедиться, что в `transcripts/` появился `.txt` только с очищенным текстом, а live-транскрипт очищен из UI.
6. Остановить llama.cpp и повторить звонок: файл не должен создаваться, в UI появится `call_error` с `redaction_failed`.

> Исторические внутренние заметки о первоначальном дизайне лежат локально в `docs/superpowers/` и намеренно не публикуются в репозитории; актуальная документация — этот файл и `README.md`.
