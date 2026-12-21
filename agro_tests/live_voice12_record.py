"""Снять эталон реальных проверок только для явно перечисленных синтетических входов.

На одном стенде, без параллельной живой серии. Сохраняется ответ провайдера
с фактической задержкой. Дальнейшие сравнения выполняются без ключа и сети.
"""
import json
import sys

from voice12_measure import corpus
from voice12_review import private, record_reviews
from voice12_run import arguments, batch, groups


def main():
    options = arguments()
    if (options.variants!='Б' or options.archive is not None or not options.ids
            or options.load!=1 or options.plan or not 0<options.deadline<=180):
        raise SystemExit('Для записи нужны --variants Б --ids ... и одна линия')
    if options.channel=='engine':
        from voice12_engine import engine as measure
    elif options.channel=='studio':
        from voice12_studio import studio as measure
    else:
        from voice12_browser import browser as measure
    meta = corpus(options.manifest)
    flow = list(groups(meta,1,ids=options.ids,variants='Б'))
    credential = sys.stdin.read().strip()
    if not credential:
        raise SystemExit('Для первоначальной записи требуется разрешённый ключ через stdin')
    root = private(options.journal.parent/'reviews')
    with options.journal.open('x') as out, measure(options) as run:
        for index,(mode,rows) in enumerate(flow):
            with batch(rows,mode,options,run.environment,cold=options.cold and not index) as work:
                case, = work
                with record_reviews(case.service.path,case.policy,credential,root,case.context) as (live,counts):
                    case.service.dual = live
                    case.trace.series['series'] = 'live'
                    run(work)
                with case.service.db() as db:
                    bills = db.execute("SELECT state,usage,sent FROM dual_audit WHERE purpose='turn_review'").fetchall()
                    if any(db.execute('SELECT 1 FROM '+table).fetchone() for table in (
                            'attempts','attempt_jobs','attempt_cards')):
                        raise ValueError('В контрольной базе обнаружена рабочая попытка')
                print(json.dumps(dict(id=case.row['id'],attempt=case.trace.series['attempt'],
                                      capture=counts,actual_calls=sum(r['sent'] for r in bills),
                                      actions=[dict(state=r['state'],usage=json.loads(r['usage'])) for r in bills]),
                                 ensure_ascii=False),flush=True)
                case.trace.mark('review_recorded',reason='observed' if counts['observed'] else 'no_observation')
                item = case.trace.snapshot(quality_ok=case.quality,receiver=case.receiver,costs=case.costs)
                out.write(json.dumps(item,ensure_ascii=False,allow_nan=False)+'\n')
                out.flush()


if __name__=='__main__':
    main()
