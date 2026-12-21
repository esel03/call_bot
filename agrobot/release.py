"""python -m agrobot.release {47,48,49,50,51,52} --help"""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .release_demo import STEPS, demonstration
from .release_evidence import (ERRORS, OK, OPEN, SCOPES, collect, combine, decode, issue,
                               mark, read, require, rights, summarize)
from .release_kit import (GUIDE, SAFE, audit, build, contents, doctor, export_evidence,
                          installed, manifest, serve)
from .release_matrix import registry

STAGES = {49: ('UI', *SCOPES), 50: ('T', 'L'), 51: ('R', 'cloud', 'models', 'audio-T', 'audio-L'),
          52: ('UI', *SCOPES)}
OPEN_QUESTIONS = ('Codex: минимум §1/7 и буквальный §6, допустимость REST demo',
                  'Codex: поставщик ОАТС, DID, очистка и доступы; Exolve исключён',
                  'Codex: TTS, оборудование, права на материалы, методика и бюджет расширения')
FORMAT = '''Один закрытый каталог на ревизию. Только синтетика и разрешённые записи.
--plan: cases[ключ] → route, probe, variant, ids; probes[probe] → criteria и строки
acceptance; ids → строки реестра, PRD и coverage. Т=T, Л=L, Р=R. NТ и VТ — кириллическая Т.
Никогда не переносить результат UI/логики на линию. Каждый вариант с чистого состояния.
Браузер и адаптеры запускает отдельно уполномоченный интегратор. Метки часов реальные.

50/51 --issue КЛЮЧ --authorize ТРАКТ --approval ФАЙЛ --reports DIR:
ровно один запрос DIR/КЛЮЧ.request.json внешней программе, без shell и автоповтора.
Файл разрешения оператора: case, build_id, operator, approval_id, issued_at, expires_at (UTC),
enabled, revoked, real_data (строго boolean), rights (точный список из плана). Для Л —
provider, dids и recipients (по два и более псевдонима согласованного списка), для cloud —
provider DeepSeek и mode CLOUD_SYNTHETIC. Только проверенная синтетика. Никаких ключей,
номеров, адресов сервисов или команд в JSON. Сначала T.AC-F-04.echo → media → models.
Исполнитель обязан сам проверить подлинность разрешения, отзыв, TTL, область и уникальность
request_id перед эффектом; запрещены запасной маршрут и выгрузка данных в отчёт.
Без исполнителя запрос не доказательство. При потере ответа сверить журнал, не повторять.

После наблюдения: DIR/КЛЮЧ.json в UTF-8. Поля case (ключ), build_id, route, at (UTC),
event_id, cause_id, run_id, conditions, expected, actual, deviation, verdict,
observed, synthetic, simulated (строгие boolean), observations (по каждому ID: actual,
locator), data (измерения), refs (роль → {file,sha256}; обычные разные файлы в DIR).
Внешние отчёты также request_id, approval_id. Только «ПОДТВЕРЖДЕНО» без отклонения
допускает положительную сверку. Отрицательные и неполные данные не закрывают вариант.
refs.events — JSON самого приложения: case build_id at run_id event_id cause_id source
owner_id real_component simulated observations data. UI: source=browser, refs.before,
refs.after, refs.http (JSONL сервера из --trace), data.receipts из x-agrobot-receipt,
У обеих проб AC-F-17 приложить refs.csv (полный ZIP) и refs.json одного и того же
среза. HTTP-квитанция скачанного формата содержит body_sha256, rows — число контактов.
AC-MP-03.correct: enterprise_before/enterprise_after, held_before/held_after, c3_allowed,
shipment_item_id, shipment_questions, vat, complete и refs.recording с вопросом.
Внешний refs.independent — независимый JSON:
case build_id run_id request_id source independent simulated revoked + журнал тракта.
Исключения AC-F-20 без UI: source=delivery; install → doctor и install_log,
boundaries → inventory (вывод 47), calendar → time_witness (независимая сверка двух меток).
Звуковые файлы — отдельные mono PCM16 WAV. AC-F-21 только восстановление, без R-139.
Для Т/Л: calls с адресами и шкалами; refs.incoming/outgoing при разговоре. Для Р:
requests по tool_call_id, effects по ключу и external_id, для облака — счётчики выхода,
не содержимое. Для models — refs.recording. Для audio-T/L: refs.incoming/outgoing/tasks,
ordinary и interruptions, общая шкала в целых мс. Поля по вариантам и пороги:
agrobot/release_probes.py (line/rest/cloud/audio), release_evidence.py (validate/_ui).

52: сохранить demo.json и repeat.json с build_id, browser_observed, http {file,sha256},
steps по --demo: в каждом receipts, screen {file,sha256}, reports {ключ: sha256 отчёта}.
Для положительного итога выполнять --reports из неизменённого распакованного комплекта.
В DIR лежат материалы первого показа, в DIR/repeat — новая серия отчётов со своими
файлами, запусками, запросами и разрешениями. Оба описания показов, их журналы
и снимки лежат в DIR. В шагах перечислить по порядку квитанции соответствующих действий,
включая создание менеджера и кампании, публикацию, импорт и открытие очереди для Агро,
новую кампанию, загрузку базы и публикацию для Проката. Квитанции интерфейса должны
совпадать с наблюдениями каждой пробы. Один процесс внутри каждой демонстрации. Проверить
происхождение журналов, содержание записей и часы независимо; хеш проверяет целостность,
не авторство. Нет доступа, метки, наблюдения или совпадения версии — НЕ ПОДТВЕРЖДЕНО.
'''


def parser():
    p = argparse.ArgumentParser(description='Поставка Agrobot v4.1. Без разрешения нет выдачи внешней пробы.')
    sub = p.add_subparsers(dest='stage', required=True)
    sub.add_parser('47', help='границы и автономный прогон компонентов')
    kit = sub.add_parser('48', help='сборка, миграция, локальный FastAPI')
    group = kit.add_mutually_exclusive_group()
    for arg in ('guide', 'doctor', 'example', 'lock'):
        group.add_argument('--' + arg, action='store_true')
    for arg in ('build', 'migrate', 'serve'):
        group.add_argument('--' + arg, type=Path)
    group.add_argument('--mark', choices=('start', 'submitted'))
    kit.add_argument('--ledger', type=Path)
    kit.add_argument('--trace', type=Path)
    for n, routes in STAGES.items():
        cmd = sub.add_parser(str(n), help=', '.join(routes))
        cmd.add_argument('--reports', type=Path)
        cmd.add_argument('--ledger', type=Path)
        options = cmd.add_mutually_exclusive_group()
        for arg in ('plan', 'format', 'registry'):
            options.add_argument('--' + arg, action='store_true')
        if n in (49, 52):
            options.add_argument('--local', action='store_true')
            options.add_argument('--demo', action='store_true')
        else:
            options.add_argument('--issue', metavar='CASE')
            cmd.add_argument('--authorize', choices=routes)
            cmd.add_argument('--approval', type=Path)
    return p


def _kit(args, files, inventory):
    if args.guide:
        return GUIDE, 0
    if args.example:
        return SAFE, 0
    if args.lock:
        return files['release.lock'].decode(), 0
    if args.mark:
        require(args.ledger is not None)
        return mark(args.ledger, args.mark, inventory['build_id']), 0
    if args.migrate:
        from .storage import migrate
        require(not args.migrate.is_symlink())
        migrate(args.migrate)
        return dict(migrated=True, build_id=inventory['build_id']), 0
    check = audit(files)
    if args.build:
        registry(files)
        if check['clean']:
            return build(args.build, files), 0
    if args.serve:
        require(args.trace is not None and not args.serve.is_symlink())
        if check['clean']:
            serve(args.serve, args.trace, inventory['build_id'])
            return dict(stopped=True), 0
    missing = doctor(files) if args.doctor else []
    if args.doctor and not missing and check['clean']:
        from .release_local import exercise, startup
        inventory['startup'] = startup()
        inventory['smoke'] = exercise()
    ready = check['clean'] and not missing
    return dict(inventory, boundaries=check, missing=missing, status=OK if ready else OPEN), 0 if ready else 2


def _rehearse(stage):
    from .release_local import exercise
    first = exercise()
    if stage == 52:
        repeat = exercise()
        for key in ('lots', 'rental', 'branches'):
            require(first[key] == repeat[key], 'replay')
        require(first['race']['acquired'] != repeat['race']['acquired'])
        return dict(first=first, repeat=repeat)
    return first


def run(args):
    stage = int(args.stage)
    files = contents()
    inventory = manifest(files)
    build_id = inventory['build_id']
    if stage == 48:
        return _kit(args, files, inventory)
    check = audit(files)
    if stage == 47:
        report = dict(inventory, boundaries=check)
        if not any(check['excluded'].values()):
            from .release_local import exercise, startup
            report['components'] = exercise()
            if check['clean']:
                report['startup'] = startup()
        report['status'] = OK if check['clean'] else OPEN
        return report, 0 if check['clean'] else 2
    matrix = registry(files)
    base = dict(stage=stage, build_id=build_id, requirements=len(matrix['ids']),
                probes=len(matrix['probes']), excluded=matrix['excluded'])
    selected = {k: case for k, case in matrix['cases'].items() if case['route'] in STAGES[stage]}
    if args.format:
        return FORMAT, 0
    if args.registry:
        return dict(base, registry=matrix), 0
    if args.plan:
        if stage == 49:
            from .release_local import profiles
            base['synthetic_profiles'] = profiles()
        for case in selected.values():
            if case['route'] in SCOPES:
                case['rights'] = rights(case['route'], case['variant'])
        return dict(base, program=list(selected), registry=matrix), 0
    if getattr(args, 'demo', False):
        return dict(base, script=matrix['demo'], evidence=STEPS), 0
    if getattr(args, 'local', False):
        local = _rehearse(stage)
        require(manifest(contents()) == inventory)
        return dict(base, components=local, acceptance=OPEN), 0
    folder = args.reports
    if folder is None:
        results = {key: dict(status=OPEN) for key in matrix['cases']}
        summary = summarize(matrix, results)
        if stage == 52:
            summary.update(demo=dict(status=OPEN), decisions=OPEN_QUESTIONS, deploy=False)
        return dict(base, status=OPEN, reason='--reports DIR', summary=summary, links=matrix['probes']), 2
    active_kit = installed(files)
    if active_kit:
        results = collect(folder, matrix, build_id, args.ledger, exports=export_evidence(folder))
    else:
        results = {k: dict(status=OPEN, reason='unverified installed kit') for k in matrix['cases']}
    key = getattr(args, 'issue', None)
    if key is not None:
        require(active_kit and key in selected and args.authorize and args.approval is not None and check['clean'])
        approval = decode(read(args.approval.parent, args.approval.name))
        require(manifest(contents()) == inventory and installed(files))
        request = issue(folder, key, selected[key], build_id, approval, args.authorize,
                        {k: v['status'] for k, v in results.items()})
        return dict(base, request=request, status=OPEN), 2
    summary = summarize(matrix, results)
    status = combine(results[k]['status'] for k in selected)
    if stage == 49:
        summary['components'] = _rehearse(stage)
    if stage == 52:
        repeat = folder / 'repeat'
        other = None
        if active_kit and repeat.is_dir() and not repeat.is_symlink():
            other = collect(repeat, matrix, build_id, args.ledger, exports=export_evidence(repeat))
        demo = demonstration(folder, build_id, results, repeat_results=other)
        summary.update(demo=demo, decisions=OPEN_QUESTIONS, deploy=False)
        status = combine([status, demo['status'], *summary['groups'].values()])
    if not check['clean']:
        status = combine([status, OPEN])
    if stage == 52 and status == OK:
        summary['components'] = _rehearse(stage)
    require(manifest(contents()) == inventory and (not active_kit or installed(files)), 'revision changed')
    return dict(base, status=status, boundaries=check, summary=summary, evidence=results,
                links=matrix['probes']), 0 if status == OK else 2


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        output, code = run(args)
    except ERRORS + (ImportError, sqlite3.Error, SyntaxError, RuntimeError) as exc:
        output = dict(status=OPEN, stage=args.stage, reason=type(exc).__name__)
        code = 2
    print(output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == '__main__':
    sys.exit(main())
