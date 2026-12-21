# Бизнес-регрессии Agro (T03, T06–T10, T17–T27)

Linux-контейнер интеграционного приложения, Python 3.12. Запуски `python -m unittest discover -s agro_tests -p <pattern>` без service credentials. Для исходной проверки проблемных тестов использована отдельная контейнерная копия исходного коммита импорта T01, содержащая точные версии agrobot ae599a9 и wiki-bot 49eedcc; тестовые БД создавались в disposable writable копии.

| Набор | Тестов | Итог |
|---|---:|---|
| schema | 8 | PASS |
| funnel | 20 | PASS |
| publication | 15 | PASS |
| imports | 10 | PASS |
| phones | 5 | PASS |
| tools | 12 | PASS |
| web_campaigns | 9 | PASS |
| web_queue | 9 | PASS |
| web_reports | 7 | PASS |
| post_call33_* | 35 | PASS |
| completion32 | 30 | PASS |
| 45_recovery | 2 | PASS |
| operations31 | 20 | PASS |
| attempts | 19 | 9 failures; одинаковые тесты падают в исходном снимке |
| refusals | 19 | 5 failures, 1 error; одинаковые тесты падают в исходном снимке |

Итого 182 проверки в выбранных полностью зелёных наборах, 38 в двух наборах с существующими исходными ошибками (23 проходят, 15 падают). Это не полный зелёный Agro suite. Отдельно исходный ARI mock suite в сравнении агента показал одинаковые 104 failing subcases до и после изменений. Проверки реальной локальной линии, ограниченного busy retry и DNC выполнены независимо, см. `live-sip-smoke.json`. Полный legacy suite в macOS sandbox также зависел от недоступного loopback и Git-истории; этот запуск не используется как статистика регрессий.

## Заключительный повтор на b0d1394 и дополнительная матрица

Локальное Python 3.11 окружение проекта. Существующие тесты выполнялись на изолированных тестовых БД.

| Набор | Проверки | Результат |
|---|---:|---|
| `tests` (объединённый набор Python) | 83 | PASS |
| `tests/test_pcm_capture.cjs` | 3 | PASS |
| `test_migration*.py` | 65 | PASS |
| `test_universal*.py` | 29 | PASS |
| `test_admission*.py` | 11 | PASS |
| `test_evidence35.py` | 24 | PASS |
| `test_scheduler.py` | 31 | 13 PASS, 15 failures, 3 errors |

Точный список 18 падающих/ошибочных тестов scheduler совпал с исходным T01 (`633f5e9`) в том же окружении; оригинальный снимок распаковывался во временный отдельный каталог. Это исходные проблемы тестовой матрицы, поэтому полная приёмка legacy scheduler остаётся открытой. Реальный busy/retry выполнен отдельно в локальном Asterisk.
