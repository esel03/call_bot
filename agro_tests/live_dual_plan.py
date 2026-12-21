"""Настоящее планирование на синтетической базе. Ключ только через стандартный ввод."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from time import sleep, monotonic
import json
import sys
import sqlite3

from test_dual_plan import Planning


def exercise(key, sample, variant):
    with ExitStack() as stack:
        case = Planning()
        stack.callback(case.doCleanups)
        case.setUp()
        case.start(sample)
        dual = case.provider(key, required=['call_plan'], timeout=.001 if variant == 'deadline' else 5)
        if variant == 'concurrent':
            # Другой писатель должен успешно изменить карточку во время сетевого ожидания.
            def edit():
                with sqlite3.connect(case.path, timeout=.2) as db:
                    until = monotonic() + 6
                    while monotonic() < until:
                        if db.execute('SELECT 1 FROM dual_audit WHERE sent=1').fetchone():
                            db.execute("""UPDATE attempt_cards SET card=json_set(card,'$.card_version',31)
                                          WHERE contact_id=?""", (case.contact,))
                            return
                        sleep(.005)
                    raise AssertionError('Отправка не зафиксирована')
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            writer = pool.submit(edit)
        result = case.prepare(dual)
        if variant == 'concurrent':
            writer.result()
        stats = [dict(r) for r in case.db.execute(
            'SELECT state,duration_ms,usage,sent FROM dual_audit WHERE purpose=? ORDER BY id', ('call_plan',))]
        questions = (result['plan'] or {}).get('questions', [])
        print(json.dumps(dict(example=sample, variant=variant, status=result['status'], reason=result['reason'],
                              source=result['source'], questions=questions, audit=stats), ensure_ascii=False), flush=True)
        if variant == 'deadline':
            case.assertEqual(result['status'], 'held')
            case.assertIn(stats[-1]['state'], ('deadline', 'provider_failure'))
            case.assert_released()
            return
        if variant == 'concurrent':
            case.assertEqual(result['reason'], 'plan_card_changed')
            case.assert_released()
            return
        case.assertEqual(result['source'], 'deepseek')
        case.assertEqual(case.prepare(dual), result)
        case.assertEqual(case.db.execute('SELECT sum(sent) FROM dual_audit').fetchone()[0], 1)
        expected = ['offers.price', 'offers.vat'] if sample == 'repeat' else ['offers.vat']
        case.assertEqual([q['path'] for q in questions], expected)
        dual.rollback()
        case.assertEqual(case.denied_dispatch(dual), 'plan_revoked')


if __name__ == '__main__':
    credential = sys.stdin.read().strip()
    if not credential:
        raise SystemExit('Отдельное разрешение и тестовый ключ обязательны')
    for scenario in sys.argv[1:] or ('repeat', 'vat', 'concurrent', 'deadline'):
        if scenario not in ('repeat', 'vat', 'concurrent', 'deadline'):
            raise SystemExit('Неизвестный сценарий')
        exercise(credential, 'vat' if scenario == 'vat' else 'repeat', scenario)
