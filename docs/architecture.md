# Организация объединённой системы

Рабочий entrypoint — `app.main:create_app` с переменной `CALL_BOT_DB`. `IntegrationRuntime` подключает бизнес-сервисы, управляющие HTTP/WS-маршруты, отдельное хранилище browser test и live runtime в зависимости от профиля. `app.bootstrap` создаёт провайдеры Wiki. Исходный WebSocket Q&A (`/ws`, `/ws/v2`, `/ws/v3`) сохраняет свои контракты.

## Границы B01–B10

| Блок плана 07 | Рабочая реализация и граница |
|---|---|
| B01 — домен | `agrobot/schema.py`, `field_values.py`, `funnel.py`, `delivery.py`; `integration/contracts.py` — адреса полей, типизированные значение/источник, общие идентификаторы. |
| B02 — конфигурация | `agrobot/api_campaigns.py`, `drafts.py`, `publication.py`; `CampaignSnapshot`, `SessionOpened`. Публикация фиксирует версию сценария, schema, прав, знаний и voice profile. |
| B03 — storage/contacts | `agrobot/storage.py`, `migration.py`, `imports.py`, `phones.py`, `refusals.py`, `evidence.py`; SQLite, проверка версии, owner scope и стабильные ссылки на материал. |
| B04 — планирование и телефония | `agrobot/attempts.py`, `scheduler.py`, `dispatch.py`, `commands.py`, `autonomous_live.py`; `integration/telephony.py` подключает live executor и ARI. |
| B05 — бизнес-диалог | `integration/model_dialogue.py` — `ModelDialogueController`, `app/llm.py` — GigaChat4, `integration/dialogue.py` — бизнес-состояние. Модель определяет намерение и формулирует реплики, контроллер принимает `FinalTranscript`, выдаёт `DialogueEffect` и фиксирует проверяемые `Observation`. |
| B06 — знания и внешние инструменты | `integration/actions.py` — `CampaignActions`, `ActionJournal`; валидаторы и поисковые примитивы в `agrobot/tools.py`, `knowledge.py`, `source_lookup.py`. Разрешения, deadline, согласие, idempotency key и `ToolReceipt` связываются со scope и версией публикации. |
| B07 — voice и media | `app/conversation.py`, `turn_detector.py`, `vad.py`, `stt.py`, `speechkit_tts.py`, `pcm.py`; `integration/voice.py`, `media.py`. Единый контроллер через `BusinessBackend` и `BusinessConversation` использует Qwen3-ASR, Silero, SpeechKit. SIP-адаптер преобразует slin16/PCM и управляет отменой/epoch воспроизведения. |
| B08 — Post-Call | `integration/postcall_models.py`, `postcall.py`, `postcall_merge.py`, `extraction.py`. `AttemptFinished`, долговечный job, `DeepSeekExtractor`, проверка `ExtractionProposal`, `BusinessDecision` и `DecisionReceipt`; результат и разрешённое следующее действие применяются согласованно. |
| B09 — API/UI | `integration/runtime.py`, `agrobot/web.py`, `api_campaigns.py`, `api_queue.py`, `api_reports.py`, `agrobot/static/manager.html` и `app.js`; `web/` — голосовой Wiki UI и campaign test. |
| B10 — composition/deployment | `app/main.py`, `app/bootstrap.py`, `integration/runtime.py`, `compose.yaml`, `deployment/`. Выбранный integrated entrypoint использует Wiki voice stack и DeepSeek Flash. Legacy исходники и тесты хранятся для миграций/сравнения. |

## Прохождение одной попытки

```mermaid
flowchart TD
  UI[Менеджер и публикация] --> SNAP[CampaignSnapshot]
  UI --> Q[Контакты и очередь]
  SNAP --> OPEN[SessionOpened / CallScope]
  Q --> SIP[LiveRuntime / ARI]
  SIP --> OPEN
  WEB[Campaign browser test] --> OPEN
  SIP --> VOICE[Wiki ContinuousConversation / VAD / STT / TTS]
  WEB --> VOICE
  OPEN --> CTRL[ModelDialogueController / GigaChat4]
  VOICE <--> CTRL
  CTRL <--> TOOLS[CampaignActions / ActionJournal]
  CTRL --> SEAL[DialogueCapture / AttemptFinished]
  SEAL --> JOB[Durable Post-Call job]
  JOB --> DS[DeepSeekExtractor / deepseek-flash]
  DS --> MERGE[Evidence validation / merge / BusinessDecision]
  MERGE --> STORE[SQLite / card / materials / decision receipt]
  STORE --> REPORT[Отчёты и экспорт]
  STORE --> Q
```

Browser test пишет в отдельную SQLite и не создаёт live dial jobs. Номера live-стенда ограничены явным allowlist локального PBX. Сохранение scope, snapshot и состояния хранилища позволяет сопоставить материалы попытки с конкретным результатом. Реальные измерения и оставшиеся критерии приведены в [отчёте приёмки](acceptance.md).
