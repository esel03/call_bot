# Приёмка объединения AgroBot + Wiki Voice

MR [#1](https://github.com/esel03/call_bot/pull/1), ветка `integration/agro-wiki`. Фиксированные источники в `SOURCE_REVISIONS.json`, изменения внесены в `call_bot`. Облачный сервер `136.234.89.74` использует существующие GigaChat4, Qwen3-ASR, SpeechKit, новый integrated web и отдельный Asterisk 22.12.0. Существующий Wiki deployment продолжает работать. Развёрнутый образ имеет OCI revision `876090eb2dc28c4c2a7b2dbebcdcafe38238b193`, последующие коммиты содержат проверки и документацию. Привязка GigaChat4 к Real-Time и `deepseek-flash` к Post-Call фиксирована.

## Итог технического прогона

Развёрнут работающий прототип на облачном стенде с локальной SIP-линией, единственным GigaChat4 в Real-Time и DeepSeek Flash в Post-Call. Полная приёмка по ТЗ 08 остаётся открытой до выполнения отмеченных ниже проверок. Бизнес-сценарии, провайдеры, реальные транспорты и управляющий интерфейс имеют отдельные свидетельства.

## Воспроизводимость

- Исходные сервисы проверены: [RPC smoke](provider-smoke.md). Реальный DeepSeek проверен на двух схемах: [JSON](evidence/deepseek-smoke.json).
- Объединённый набор Python — 83/83 (`python -m unittest discover -s tests -v`), Node PCM — 3/3. [Бизнес-регрессии Linux и сравнение baseline](evidence/agro-business-regression.md): 182 проверки в выбранных полностью зелёных Linux наборах; дополнительно migration 65/65, universal 29/29, admission 11/11, evidence 24/24 в локальном окружении. В attempts/refusals и scheduler воспроизводятся исходные ошибки, см. сравнение.
- Real-Time и Post-Call: [браузерный DNC, Wiki Q&A и Агро 1:N](evidence/browser-voice-smoke.json). [Б1 и Б2, первичный прогон Б3/Б4](evidence/campaign-outcomes-first.json), [повтор Б3/Б4 с реальным provider и точными датами](evidence/campaign-outcomes-verified.json), [повторное извлечение из первоначальных закрытых материалов](evidence/deepseek-callback-replay.json).
- Телефония: [реальный SIP answered/DNC, busy/retry, материалы и цифровое перебивание](evidence/live-sip-smoke.json). [Первая запись callback](evidence/sip-callback-first-smoke.json) обнаружила произнесённую словами дату и подтвердила исправление записи; [вторая попытка](evidence/sip-callback-second-smoke.json) сформировала точное время, но не приняла согласие поверх прерванной сверки. [Итоговый реальный SIP callback](evidence/sip-callback-final-smoke.json) подтвердил доставку сверки ARI MARK, согласие, две записи и единственное задание `2026-12-22T18:30:00+00:00`. [No-answer](evidence/sip-no-answer-final-smoke.json) зарегистрировал 20 с звонка без соединения, единственный retry и отсутствие голосовой сессии. Обе будущие тестовые заявки приостановлены.
- Задержка: [30 браузерных замеров](evidence/browser-latency-smoke.md), [данные](evidence/browser-latency-smoke.json), [30 реальных SIP-замеров первоначальной серии](evidence/sip-latency-smoke.json) и [повторная серия после исправления записи](evidence/sip-latency-recording-retest.json). P90 — 1290,15 мс до первого PCM браузерного тракта и 1220 мс по синхронным цифровым дорожкам принимающей SIP-стороны на повторном прогоне. В первичной длинной попытке измерение SIP P90 1240 мс действительно, но app evidence осталось pending. Повтор дал 30/30 реплик, 30/30 подтверждённых полей, 30/30 источников с цитатой и аудиофрагментом, обе WAV-записи прошли проверку SHA, CSV/JSON доступны. Границы треков проверены по terminal duration, исходный результат сохранён. Браузерный player ACK при измерении first PCM эмулировался. Дополнительно [30/30 реальных цифровых WebAudio воспроизведений в Chromium с настоящим player ACK](evidence/browser-playback-smoke.json) дали P90 1348,2 мс и максимум 1368,8 мс. Это отдельный Wiki Q&A, а физическая акустика браузера и полный замер через campaign UI остаются открытыми.
- Вторая отрасль через manager API: [zero-code результата](evidence/zero-code-smoke.json), 2 заявки, исправление [7,2], 3 формата БЗ, dedup CSV, озвученная справка, согласованная mock write, фраза ожидания свыше 1 с.
- Отрисовка четырёх менеджерских экранов: [headless Chromium](evidence/management-ui-smoke.json), без JS-ошибок на 1440×900. [Создание и публикация независимого профиля с нуля через реальные UI controls](evidence/manager-config-smoke.json): скаляр и 1:N, правило, БЗ, REST read/write с согласием, CSV dedup. API использовался исключительно для чтения результата.
- [Организация пакетов и границы B01–B10](architecture.md).

## Матрица реализации плана 07

| Этап | Задачи | Подтверждённое состояние | Оставшиеся проверки/работа |
|---|---|---|---|
| Э0 | T01–T04 | Импорт фиксированных snapshots в T01, исходные Wiki-тесты и реальные проверки провайдеров, baseline бизнес-ядра, DeepSeek adapter | Legacy suites attempts/refusals содержат исходные ошибки, см. отчёт |
| Э1 | T05–T10 | DTO scoped session/snapshot/fields/events/capture; schema/funnel переиспользованы; generic collection routes, versioned publish и SQLite; проверенные schema/funnel/publication/import/45-recovery | 65/65 существующих миграционных регрессий прошли. Извлечение всех старых helpers и проверка данных конкретного исторического deployment остаются неполными |
| Э2 | T11–T16 | Общий `DialogueController`, GigaChat4 schema, typed evidence, readback и два уточнения; локальные регрессии, реальные browser 1:N correction, DNC | Б1–Б5 и DNC демонстрированы в browser test. Полный набор прочих ветвей требует расширения. Реальный callback подтверждён |
| Э3 | T17–T22 | Реальная очередная попытка, дедупликация, live DNC, busy/no_answer, callback и ограниченный retry; scoped action journal, idempotency, 409/reconfirm, status reconciliation на повторе, pinned KB; business tests | Проверка реального внешнего произвольного write и автономного восстановления unknown-операций после рестарта остаётся неполной; mock write выделен отдельно |
| Э4 | T23–T27 | Долговечный finish/job, snapshot, DeepSeek extractor, lease и однократное применение, real model smoke двух схем; реальные browser и SIP результаты | Полное доказательство restart concurrency для всех live состояний не выполнено |
| Э5 | T28–T32 | Wiki VAD/STT/TTS + один controller, всё исходное WS, браузерный test mode; DNC из аудио, Q&A с 2 ссылками, Агро Б5 | Проверки реальной акустики браузера и всех голосовых профилей требуют расширения |
| Э6 | T33–T36 | Приватный реальный Asterisk 22.12, ARI и media WebSocket; 16/24k conversion, autonomous executor, действительный answered/DNC, занято, недозвон, callback и повтор. | Дополнительные SIP разговоры (1:N, restart), полная SLA проверка физического звучания в браузере и campaign UI и параллельность кампаний |
| Э7 | T37–T40 | Сохранены четыре экрана, редакторы, версия/публикация, очередь, отчёты, browser test, реальные API/экспорт SIP попытки; новая кампания с 1:N/rule/KB/REST создана через UI | Сквозная ручная приёмка бизнес-пользователем вне автоматизированного браузерного теста |
| Э8 | T41–T44 | В рабочем deployment выбраны единый Wiki voice + DeepSeek, integrated startup без импортов старых model studio; browser first PCM P90 1290,15 мс, реальный цифровой WebAudio P90 1348,2 мс, SIP P90 1220 мс (30/30), цифровые перебивания SIP 320 мс и Chromium 414,2 мс | Исходники legacy сохранены для регрессий, не все T41 cleanup выполнены; физическая акустика браузера и отдельная серия campaign UI, все NFR/FR критерии и бонусы требуют отдельного статуса |

## FR / AC (ТЗ 08)

| Требование / проверка | Задачи плана 07 | Факт приёмки и ограничение |
|---|---|---|
| FR-01 / AC-01 | T08, T09, T37, T40 | API и UI редакторов, versioned publication и начальный Агро; новая отрасль с отдельным профилем, schema 1:N, правилами, БЗ и REST read/write создана с нуля через UI. Второй отраслевой voice test через manager API с реальными моделями. Параллельные live кампании остаются бонусной проверкой |
| FR-02 / AC-02 | T11, T12, T14, T21, T37, T40 | Декларативный сценарий, typed controller, CSV/JSON/Markdown публикация и подтверждённый scoped voice read второй отрасли; отдельный Wiki Q&A со ссылками |
| FR-03 / AC-03 | T06, T13, T16, T26, T39 | Реальная браузерная карточка offers с двумя культурами, 16000 и 12500 после изменения первой позиции; generic unit tests |
| FR-04 / AC-04 | T07, T14, T18, T26, T39 | Четыре независимые оси, реальный busy/no_answer/retry, DNC, отказ, browser callback Б3 и Б4. Реальный SIP callback с отдельным согласованным successor подтверждён на точную дату. Обработка перебивания во время длинной сверки проверена |
| FR-05 / AC-05 | T21, T22, T38, T42 | Декларации read/write созданы через UI. Mock idempotency/reconcile, scope/consent, реальный голосовой тест 1500 ms mock wait и success-ID в изолированном профиле. Реальный внешний транзакционный провайдер не конфигурировался |
| FR-06 / AC-06 | T19, T30, T33–T36 | Реальный локальный Asterisk SIP/ARI и WebSocket media, реальный Qwen ASR и SpeechKit; browser test отделён от live данных |
| FR-07 / AC-07 | T17–T20, T34, T35, T38 | Проверенный локальный автодозвон, реальный повтор busy через заявленный интервал и лимит, реальный no_answer с одним будущим retry, подтверждённый callback, DNC. Dedup/окна/restore business tests. Полная restart матрица остаётся |
| FR-08 / AC-08 | T02, T12, T28–T33, T42 | Облачный real stack; 30 browser PCM и 30 реальных цифровых WebAudio ответов в Wiki UI, 30 действительных SIP цифровых samples (повтор после исправления записи подтвердил все 30 источников), реальные цифровые перебивания SIP DNC 320 мс и Chromium 414,2 мс. Подробная оценка SLA ниже |
| FR-09 / AC-09 | T13, T14, T21, T22, T30, T34, T39 | Evidence, readback, 1:N коррекция и DNC; действительные audio/transcript source refs; тест значений при перебивании |
| FR-10 / AC-10 | T23–T27 | Реальный `deepseek-flash`, durable result на двух схемах и живых/тестовых попытках; mock repeat/lease и независимые terminal статусы |
| FR-11 / AC-11 | T26, T34, T39 | Существующие менеджерские отчёты/экспорт и база отказов; реальные ссылки SIP на CSV/JSON/аудио/цитату; в длительном повторе 30/30 источников HTTP 200 и запись ready, SHA совпадают. Полный сквозной UI отчёта требует ручной приёмки |
| FR-12 / AC-12 | T09, T16, T27, T40 | Агро-Б1–Б5 и DNC подтверждены browser test с реальными моделями. Б5 с двумя культурами и исправлением. Альтернативный профиль создан через UI, отдельно на manager API и реальных voice providers проверены две строки другой схемы, адресное исправление, pinned KB и mock write. Сквозной второй профиль от UI до голоса в одном прогоне требует проверки |
| FR-13 / AC-13 | T31, T37–T40, T44 | Четыре менеджерских экрана в одном веб-сервисе, исходный Wiki Q&A, защищённый менеджерский API, отдельный voice test; проверено отображение четырёх экранов и создание/изменения/публикация/импорт новой кампании в headless Chromium. Полный сквозной ручной UI-прогон от настройки до результата и экспорта остаётся |

## NFR (ТЗ 08)

| Требование | Задачи плана 07 | Результат |
|---|---|---|
| NFR-01 | T28–T33, T42 | 30/30 браузерных transport samples, P90 до первого PCM 1290,15 мс. Отдельно 30/30 фактических цифровых WebAudio воспроизведений в Wiki UI, P90 1348,2 мс с реальными ACK. SIP — 30/30 цифровых измерений, P90 1220 мс. Физический микрофон/динамики и отдельная серия campaign UI остаются для полной приёмки. |
| NFR-02 | T29, T30, T33, T34, T42 | По одному фактическому цифровому перебиванию на профиль. SIP 320 мс ([MixMonitor](evidence/live-sip-smoke.json)), Chromium Wiki UI 414,2 мс ([WebAudio](evidence/browser-barge-smoke.json)), новый ответ завершён реальным ACK. Mock late generation/ACK/flush tests. Полная физическая акустика и отдельная серия campaign UI остаются. |
| NFR-03 | T21, T22, T42 | Логический API deadline 3s; подтверждение и защита mock/write journal; реальная озвученная wait phrase, успешный тестовый external ID после consent; recovery и 409 проверены тестовыми адаптерами, не произвольным реальным business API. |
| NFR-04 | T17–T27, T34, T43 | Durable finish/result and job tests, duplicate/conflict, реальный busy retry/DNC, тест `45_recovery`; legacy attempts/refusals/scheduler и ARI mock baseline содержат исходные ошибки. |
| NFR-05 | T05, T08, T10, T17–T20, T43 | Scoped campaign snapshots и separate test DB; проверка нескольких реально параллельных кампаний остаётся бонусом. |
| NFR-06 | T13, T14, T22, T26, T30, T39 | Реальные ссылки аудио, transcript, receipt и адресная правка; unit tests unknown, revision, readonly ACK. |
| NFR-07 | T05, T18, T22, T33, T38, T44 | Owner/scope, secret env, localhost ARI/media, E164 allowlist test numbers, CSRF, Origin и admin auth управляющего сервиса. Внешние business tools по умолчанию запрещены; полная security regression матрица не выполнялась. |
| NFR-08 | T02, T06, T09, T10, T32, T41, T43 | Исходный Wiki реальный Q&A и regression tests, 65/65 migration fixtures и schema/funnel, UI перенастройка. Проверка конкретной исторической production DB и пользовательская приёмка всей системы требуют доп.проверок. |
| NFR-09 | T10, T24, T35, T38, T39, T44 | API tree/capabilities, Post-Call state, reasons, source refs и результаты диагностики; полные distributed health и recovery diagnostics требуют доп.проверки. |
| NFR-10 | T11–T12, T25, T28–T32, T41 | Рабочие `app.main` integrated profile и SIP/browser используют общий `DialogueController` + Wiki voice, второй контур `DeepSeekExtractor`; legacy runtime файлы сохранены в исходниках и не входят в выбранный runtime. |

Очередь поддерживает ограничения и восстановление. Бонусные сценарии сквозного restart/pending external write и параллельности ≥2 требуют отдельного прогона, произвольный post-call webhook остаётся неполной реализацией.

## Доступ к развёрнутому сервису

Облачный сервер `136.234.89.74`, новый `call-bot-web` слушает приватный `127.0.0.1:8002`. Исходный публичный Wiki proxy и контейнеры не заменены. Управляемый профиль конфигурируется файлом `/opt/call_bot-state/runtime.env`, секреты в защищённых env-файлах. Для доступа с локального компьютера пользователя открыть SSH-туннель:

```sh
ssh -N -L 8002:127.0.0.1:8002 root@136.234.89.74
```

Открыть [http://localhost:8002/manager](http://localhost:8002/manager). Имя пользователя и пароль для авторизации доступны на сервере в защищённом `/opt/call_bot-state/runtime.env` (поля `CALL_BOT_ADMIN_USER` и `CALL_BOT_ADMIN_PASSWORD`). Браузерный WebSocket работает на localhost, UI защищён от чужого origin/cross-site мутаций. Система настроена для разрешённых локальных SIP тестовых номеров, внешних исходящих маршрутов не открыто. Изолированный observation-контейнер `call-bot-zero-test` с данными синтетической второй отрасли и mock инструментами работает отдельно на loopback порту 8003.
