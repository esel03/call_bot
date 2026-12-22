# Приёмка объединения AgroBot + Wiki Voice

MR [#1](https://github.com/esel03/call_bot/pull/1), ветка `integration/agro-wiki`. Фиксированные источники в `SOURCE_REVISIONS.json`, доработки находятся в `call_bot`. Облачный стенд `136.234.89.74` использует существующие GigaChat4, Qwen3-ASR, SpeechKit, новый integrated web и отдельный Asterisk 22.12.0. Существующий Wiki deployment продолжает работать. Развёрнутый образ имеет OCI revision `cb883b10054744f9691e271667268b17fa30d595`, последующие коммиты содержат тестовые скрипты, доказательства и документацию. Измерения SLA и реальный SIP проведены на `b9101cb`, в `cb883b1` изменено только начальное состояние воронки тестового маршрута. Привязка GigaChat4 к Real-Time и `deepseek-flash` к Post-Call фиксирована.

## Итоги и условия демонстрации

**Стендовая техническая приёмка обязательного MVP завершена 21 декабря 2026 года.** Подтверждены AC-01–AC-13 и NFR-01–NFR-10 в предусмотренных локальных SIP и браузерных профилях. Все три бонуса реализованы и проверены отдельно: восстановление очереди, две одновременные автономные кампании и post-call webhook через изолированный HTTP fixture.

Рабочий стенд с локальным SIP-абонентом, автономной очередью, менеджерским UI, Wiki Q&A и двумя контурами обработки. Все измерения голоса проводились с синтетическими русскими репликами, реальными модельными провайдерами и цифровыми media endpoints браузера и SIP. Физические микрофон и динамики, а также внешняя PSTN-линия не использовались. Для транзакционных REST-проверок применён действительный изолированный HTTP-сервис, для бизнес-демонстраций браузерные write используют явно обозначенный mock. Внешний бизнес-провайдер и webhook получателя на стенде не настроены.

## Воспроизводимые результаты

- Реальные RPC GigaChat4, Qwen3-ASR, SpeechKit: [provider smoke](provider-smoke.md). Реальный DeepSeek на двух схемах: [JSON](evidence/deepseek-smoke.json). Браузерный DNC, Wiki Q&A с двумя источниками и Агро 1:N: [первый сквозной smoke](evidence/browser-voice-smoke.json). [Wiki Q&A на последней сборке](evidence/wiki-qa-latest-smoke.json) — два источника Wikipedia и 639666 байт WAV.
- Объединённые тесты последней runtime-сборки: macOS Python 3.11 — 115/115, Node PCM — 3/3, Linux Python 3.12 Docker — 114/115, один пропуск необязательного ffmpeg-теста. Дополнительно 8 тестов отчётов и 24 теста evidence прошли на обоих окружениях. [Финальные 115 тестов](evidence/final-runtime-acceptance-suite.json), [предыдущие 114](evidence/latest-integrated-test-suite.json), [113](evidence/vad-integrated-retest.json), [111](evidence/final-integrated-test-suite.json). Проверены ошибки LLM/TTS/DeepSeek, bounded recovery, schema/capture, конфликты, lease, scoped authorization, управление доставкой и late ACK.
- [Полное сравнение legacy baseline](evidence/legacy-full-regression.json) воспроизвело в исходном коде и объединении одни и те же 225 failures, 61 errors, 5 skips. В промежуточной версии обнаруженная новая регрессия переименования исправлена. Повтор на финальном runtime: 1404 теста, те же 286 идентификаторов ошибок исходного набора из 1398 тестов, 5 skips, новых идентификаторов нет. [Итоговое сравнение](evidence/legacy-final-runtime-regression.json). [Выборочные зелёные бизнес-наборы](evidence/agro-business-regression.md), включая 65/65 миграций, 29/29 универсальных контрактов, 24/24 evidence и 11/11 admission.
- [Миграция копии существующей SQLite стенда](evidence/migration-existing-db-smoke.json): версия 27→27, 22 таблицы с совпадающими количеством строк и SHA-256, integrity ok, 0 нарушений foreign keys. Историческая БД не использовалась для разрушающей проверки.
- [Б1–Б2 и первоначальный Б3–Б4](evidence/campaign-outcomes-first.json), [уточнённые Б3–Б4](evidence/campaign-outcomes-verified.json), [переизвлечение закрытых материалов](evidence/deepseek-callback-replay.json). [Агро через реальный UI](evidence/agro-ui-final-smoke.json): две публикации без перезапуска, открытая и последующая сессии читают свои версии БЗ, справочная цена 14321 из объявленного CSV, Б5 с двумя культурами и ценами 16000/12500 после корректировки первой. 27 реальных playback ACK, успешный Post-Call и видимые квитанции read; нет live-очереди. Сохранён [первый неудачный прогон](evidence/agro-ui-first-smoke.json).
- [Другая отрасль через реальный manager UI](evidence/manager-e2e-cloud.json): новая схема с полем и таблицей, rule, Markdown/JSON/CSV БЗ в опубликованном профиле, REST read/write, импорт с дедупликацией; 16 playback ACK, две позиции с исправлением длительности до [7,2], озвученная фраза ожидания свыше 1 с, consent и mock external_id, успешный DeepSeek, live-очередь пуста. [Первоначальная настройка через UI](evidence/manager-config-smoke.json), [отдельный API-прогон](evidence/zero-code-smoke.json).
- [Реальный SIP answered/DNC, busy/retry и перебивание](evidence/live-sip-smoke.json), [callback](evidence/sip-callback-final-smoke.json) с подтверждённым временем `2026-12-22T18:30:00+00:00` и одним заданием, [no-answer](evidence/sip-no-answer-final-smoke.json) с одним retry, отсутствием голосовой сессии и сохранённым техническим исходом. Будущие тестовые заявки приостановлены. [Первая](evidence/sip-callback-first-smoke.json) и [вторая](evidence/sip-callback-second-smoke.json) попытки callback сохранены.
- SIP 1:N: исходные прогоны выявили сбои fixture и пропуск короткой реплики; [первый](evidence/sip-table-first-smoke.json), [второй](evidence/sip-table-second-smoke.json), [третий](evidence/sip-table-third-smoke.json), [четвёртый](evidence/sip-table-fourth-smoke.json). Последний содержит независимый PCM и точное воспроизведение VAD до и после исправления. [ASR preflight](evidence/sip-table-retest-preflight.json) распознал шесть тестовых фраз после G.711. [Повторный запуск локального SIP через UI](evidence/manager-live-table-vad-final.json) сохранил две позиции, но ASR сократил первую часть второй фразы. [Пятый прогон](evidence/sip-table-fifth-smoke.json) зафиксировал пропущенные части, exact PCM и новую регрессию. [Реальный повтор Qwen ASR](evidence/sip-table-vad-asr-replay.json) на той же записи после исправления дал точные обе проблемные фразы. [Реальный повтор той же публикации](evidence/sip-table-repeated-final-smoke.json) распознал все шесть фраз, исправил прежнюю первую строку, сохранил вторую и добавил третью; все три источника разрешились по своим attempt ID, два WAV и экспорт готовы. [Чистый заключительный SIP-прогон](evidence/sip-table-clean-final-smoke.json) — шесть распознанных фраз, две подтверждённые позиции, первая исправлена на «токарный станок», вторая «Фрезерный станок» сохранена. Два WAV16k с совпавшими SHA-256, два источника HTTP 200 с точными цитатами и аудио, CSV/JSON HTTP 200; DeepSeek Post-Call done с первой попытки, действие complete. [Browser/SIP parity](evidence/sip-browser-parity-final.json) на той же публикации и шести исходных PCM: обе позиции совпадают, четыре оси одинаковы (`answered`, `Новая`, `complete`, `active`), 7 реальных playback ACK, успешный provider, очередь не изменена. [Первый прогон сравнения](evidence/sip-browser-parity-first.json) выявил несовпадение начального этапа, исправленное `cb883b1`.
- [Четыре менеджерских экрана](evidence/management-ui-smoke.json), проверены Chromium 1440×900 и отсутствие JS-ошибок. [Финальный UI отчёт](evidence/manager-reports-clean-final.json) отобразил две корректные позиции и четыре оси, фильтр запуска, точную цитату исправления и воспроизвёл аудио, Range 206, scoped DNC owner, 13 реплик журнала и два повторных идентичных JSON/ZIP экспорта. [Предыдущий UI отчёт](evidence/manager-reports-smoke.json) сохранил факт проверки исторических строк с review. Все три голосовых провайдера в диагностике ready. Приватность live/observation/browser_test подтверждена отдельно, включая Origin, CSRF, авторизацию, чужой scope, revoke и отсутствие секретов в model payload.
- [Организация пакетов и границы B01–B10](architecture.md), [запуск и переменные окружения](../README.md).

## Реальный SLA

| Профиль | Пригодные наблюдения | P90 end-of-speech → начало цифрового воспроизведения | Barge-in до прекращения старого звука |
|---|---:|---:|---:|
| Wiki UI / WebAudio | 30/30 | 1348,2 мс | 414,2 мс |
| Campaign test UI / WebAudio (последняя сборка) | 30/30 | 1005 мс | 255,9 мс |
| SIP/ARI / цифровые дорожки локального абонента | 30/30 | 1220 мс | 320 мс |

Цель ≤1,5 с, P90≤2 с и barge-in≤500 мс выполнены в измеренных профилях. [Методика браузерных замеров](evidence/browser-latency-smoke.md), [Wiki](evidence/browser-playback-smoke.json), [перебивание Wiki](evidence/browser-barge-smoke.json), [Campaign после VAD](evidence/campaign-playback-vad-retest.json), [перебивание Campaign после VAD](evidence/campaign-barge-vad-retest.json), [первоначальная Campaign серия](evidence/campaign-playback-final.json), [первоначальное перебивание](evidence/campaign-barge-final.json), [SIP](evidence/sip-latency-recording-retest.json), [перебивание SIP](evidence/live-sip-smoke.json). Wiki также имеет 30 измерений до первого PCM (P90 1290,15 мс). SIP повтор подтвердил 30/30 полей и источников с цитатой и аудиофрагментом, обе WAV-записи прошли проверку SHA, CSV/JSON доступны. Первоначальная длинная попытка SIP имела P90 1240 мс, но незавершённое evidence, см. [сохранённый прогон](evidence/sip-latency-smoke.json).

## Матрица реализации плана 07

| Этап | Задачи | Подтверждённое состояние |
|---|---|---|
| Э0 | T01–T04 | Фиксированные исходные snapshots, Wiki и бизнес baseline, реальные RPC и DeepSeek. Legacy failures воспроизведены и сравнены |
| Э1 | T05–T10 | DTO scoped session/snapshot/fields/events/capture; schema/funnel, generic collection routes, versioned publish и SQLite; legacy migration и копия реальной БД |
| Э2 | T11–T16 | Общий DialogueController, GigaChat4 schema, evidence, readback, два уточнения; B1–B5, DNC, 1:N correction и unknown review |
| Э3 | T17–T22 | Реальная очередная попытка, dedup, busy/no_answer/retry, callback, DNC; scoped action journal, idempotency, 409 новое согласие, late receipt и status reconciliation через loopback HTTP; pinned KB |
| Э4 | T23–T27 | Долговечные finish/job, snapshot, реальный DeepSeek, lease и однократное применение; отдельная обработка технического исхода; tests extractor failure и concurrent card |
| Э5 | T28–T32 | Wiki VAD/STT/TTS и общий controller, сохранённый WS v1/v2/v3, реальные browser test и Q&A, реальные WebAudio ACK |
| Э6 | T33–T36 | Приватный реальный Asterisk 22.12, ARI + media WS, 16/24 kHz, автономные answered/DNC, busy, no_answer, callback и retry. SIP 1:N на чистой карточке и адресная корректировка в реальном звонке, паритет того же сценария с browser test |
| Э7 | T37–T40 | Четыре экрана, редакторы, версия/публикация, очередь, отчёты, browser test, источники и экспорт; обе отрасли созданы и проверены голосом через UI |
| Э8 | T41–T44 | Active composition без legacy модельных/голосовых графов, фиксированные провайдеры, реальные SLA, диагностический UI, migration/baseline. Итоговые сквозные проверки, очередь после двух рестартов, реальная параллельность и webhook fixture завершены |

## FR / AC (ТЗ 08)

| Требование / проверка | Задачи плана 07 | Факт приёмки |
|---|---|---|
| FR-01 / AC-01 | T08, T09, T37, T40 | Два разных отраслевых профиля и новая публикация через UI, старая сессия сохраняет исходный snapshot и новая видит новые данные. Фактический результат Агро и второй отрасли |
| FR-02 / AC-02 | T11, T12, T14, T21, T37, T40 | Декларативный диалог, scoped справочник трёх форматов, реальный коммерческий CSV lookup и возврат к сбору, Wiki Q&A с источниками |
| FR-03 / AC-03 | T06, T13, T16, T26, T39 | Две позиции с разными ID, два разных числовых значения, адресное исправление первой, типы/unknown/null через регрессии |
| FR-04 / AC-04 | T07, T14, T18, T26, T39 | Четыре оси, B1–B5, DNC, busy/no_answer/retry, согласованный SIP callback |
| FR-05 / AC-05 | T21, T22, T38, T42 | Реальный UI редактор read/write; голосовой mock wait/consent/external_id; реальные HTTP fixture проверки timeout/deadline, 409/reconfirm, идемпотентность, late receipt, unknown/reconciliation и revoke |
| FR-06 / AC-06 | T19, T30, T33–T36 | Реальный локальный Asterisk SIP/ARI, media WS, Wiki voice, запись и обработка terminal, чистый SIP-звонок с двумя позициями и исправлением, browser test с эквивалентными значениями и четырьмя осями без live side effects |
| FR-07 / AC-07 | T17–T20, T34, T35, T38 | E.164/CSV dedup, окна/часовые пояса, реальный busy retry, no_answer, callback, DNC; restore и ограничения в реальном прогоне с двумя рестартами |
| FR-08 / AC-08 | T02, T12, T28–T33, T42 | 30/30 фактических WebAudio для Wiki и Campaign, 30/30 SIP, barge-in 414,2/255,9/320 мс. Все пороги SLA соблюдены на цифровом стенде |
| FR-09 / AC-09 | T13, T14, T21, T22, T30, T34, T39 | Readback/delivery, два unknown → manager_review, адресная коррекция первой цены, сохранение второй и отклонение устаревшего ACK; реальные audio/transcript source refs |
| FR-10 / AC-10 | T23–T27 | Реальный DeepSeek и validated proposal для двух схем, успешный чистый SIP 1:N с Post-Call done с первой попытки, durable result, duplicate/conflict, lease generation и failover в review по ограниченным попыткам, технический недозвон без extractor |
| FR-11 / AC-11 | T26, T34, T39 | Устойчивый JSON/CSV, реальные SIP транскрипты и аудио, цифры и квитанции в browser test, scoped source API; фактическая таблица, переход к цитате, аудиопроигрыватель, Range 206, журнал и база DNC; повторный JSON/CSV ZIP с идентичными хешами |
| FR-12 / AC-12 | T09, T16, T27, T40 | Агро B1–B5, DNC, два лота и исправление, вторая отрасль от настройки до голосового результата с реальным read и mock write |
| FR-13 / AC-13 | T31, T37–T40, T44 | Четыре экрана, реальный browser test, создание/импорт/публикация/запуск локального SIP через UI; фактический переход от результата к источникам и двум стабильным экспортам через UI |

## NFR (ТЗ 08)

| Требование | Задачи плана 07 | Результат |
|---|---|---|
| NFR-01 | T28–T33, T42 | P90 1348,2 мс Wiki; 1005 мс Campaign; 1220 мс SIP, по 30 пригодных замеров. Выполнено на цифровом media endpoint |
| NFR-02 | T29, T30, T33, T34, T42 | Фактическое прекращение старого звука WebAudio Wiki 414,2 мс, Campaign 255,9 мс, SIP 320 мс, подтверждено воспроизведение новых ответов |
| NFR-03 | T21, T22, T42 | Реальный HTTP deadline 3 с, wait phrase >1 с, consent и квитанция, 409/reconfirm, unknown и сохранение ключа без повторного POST. 11 интеграционных loopback HTTP-тестов |
| NFR-04 | T17–T27, T34, T43 | Durable job, повтор/conflict/lease, реальный busy/DNC, no_answer, HTTP recovery после потери ответа и рестарта, два рестарта реальной очереди, terminal replay и stale lease fencing на копии, целостность миграции |
| NFR-05 | T05, T08, T10, T17–T20, T43 | Две независимые конфигурации, scope, snapshot/voice state, отдельная observation DB; holds/DNC через два реальных рестарта и тесты; 2 параллельные автономные кампании подтверждены изолированным реальным SIP-прогоном |
| NFR-06 | T13, T14, T22, T26, T30, T39 | Цитаты, audio, receipt, адресные правки, unknown/null и недоставленная сверка, проверка цифровых материалов SIP |
| NFR-07 | T05, T18, T22, T33, T38, T44 | Owner/scope, auth, live rights/revoke, Origin/CSRF, секреты в env, allowlist локального SIP и REST, provider payload без credentials |
| NFR-08 | T02, T06, T09, T10, T32, T41, T43 | Сохранённый Wiki Q&A/WS, два Zero-Code профиля из UI, миграция копии SQLite и 65/65 migration fixtures, baseline без новых идентификаторов ошибок |
| NFR-09 | T10, T24, T35, T38, T39, T44 | Диагностика фактических LLM/ASR/TTS, очередь и состояния/ошибки Post-Call, stalled leases и unknown actions. Controlled provider failure, reason, review и source tests |
| NFR-10 | T11–T12, T25, T28–T32, T41 | Единый DialogueController и Wiki ContinuousConversation, отдельный DeepSeekExtractor, import/entrypoint regression, legacy модельные файлы оставлены для совместимости и исключены из активного runtime |

## Бонусы

- Post-call webhook реализован с долговечной очередью, ограничением кампаний/полей, стабильным ключом идемпотентности и lease. Шесть реальных loopback HTTP-тестов `tests/test_postcall_webhook.py`, по умолчанию отключён, прошлые решения не отправляются.
- Восстановление операций после потери ответа, рестарта сервиса и истечения lease проверено на HTTP fixture. [Полный реальный прогон очереди](evidence/sip-queue-restart-smoke.json) прошёл два плановых рестарта: сохранены ID будущих заданий и pinned snapshot, две разные кампании фактически вызвали два локальных номера последовательно на capacity=1, общий recipient удержан в запретном интервале до и после второго рестарта. DNC старт запрещён HTTP 409. В отдельной копии БД повторены реальные terminal events, конфликтный повтор, истёкший lease и fencing: один результат и одно следующее задание. [Реальная параллельность двух кампаний](evidence/sip-parallel-capacity2-smoke.json) — одновременное ringing 18 957 мс, 4 канала Asterisk / 2 звонка, общий ресурс 2/2 и независимые snapshots, голоса и данные. Временная база и runtime остановлены, основной контейнер, конфигурация и состояние восстановлены.

## Доступ к развёрнутому сервису

[Заключительная проверка состояния](evidence/final-deployment-health.json): исходный Wiki, live и observation HTTP 200, PBX active, GigaChat4/Qwen3-ASR/SpeechKit ready, DeepSeek настроен, 0 зависших Post-Call jobs, 0 unknown actions, 0 активных SIP каналов/звонков. Все пять запусков с будущими тестовыми заданиями приостановлены.

Облачный сервер `136.234.89.74`, `call-bot-web` слушает приватный `127.0.0.1:8002`. Nginx проксирует публичный HTTPS на объединённое приложение. Откройте [менеджерский интерфейс](https://136.234.89.74/manager) или [Wiki Q&A](https://136.234.89.74/). Публичная сборка `6f4d05517888ef43b7b0b78f049ee58788cddb8d` прошла [проверку HTTPS и Chromium](evidence/public-https-smoke.json). Последующая сборка `02d2971ddb80dd9a4db18603071b58da2995b20f` прошла [анонимный UI и голосовой тест](evidence/public-demo-smoke.json); настроен таймер автоматического продления сертификата. Исходные Wiki контейнеры продолжают работать. Управляемый профиль конфигурируется файлом `/opt/call_bot-state/runtime.env`, секреты в защищённых env-файлах. Для административного доступа через локальный SSH-туннель:

```sh
ssh -N -L 8002:127.0.0.1:8002 root@136.234.89.74
```

Локальная ссылка при активном туннеле — [http://localhost:8002/manager](http://localhost:8002/manager). Для открытой проверки на публичном IP включён `CALL_BOT_PUBLIC_DEMO=true` в `/opt/call_bot-state/runtime.env`, доступ к управлению и тестовому разговору открыт без логина и пароля. Посетители работают в общем демонстрационном профиле. Действуют проверки Origin/Host и CSRF. Система настроена для разрешённых локальных SIP тестовых номеров. Изолированный observation-контейнер `call-bot-zero-test` с синтетическими данными и mock инструментами работает отдельно на loopback порту 8003.
