"""Неизменяемые входы и порядок нагрузочных серий §12.1. Ключей и выхода в сеть нет."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agrobot.api_reports import Reports
from agrobot.dual import Dual, digest
from agrobot.dual_plan import training_map, training_example
from agrobot.studio_publication import _publish_state
from agrobot.speed_settings import configure
from dual_support import synthetic
from voice12_measure import CHANNELS, LOADS, MODES, Trace, corpus
from voice12_review import Replay


def study(row):
    """Начальное состояние контрольного разговора. Из разметки в движок не передаются ответы."""
    prior = row['prior']
    if prior == 'stock':
        return {}
    card = training_example('vat' if prior in ('vat', 'volume_second') else 'repeat')
    item = card['offers'][0]
    item['product'] = card['facts']['offers/P1/product']['value'] = row['product']
    if prior == 'volume_second':
        item['vat'] = 'включён'
        card['facts']['offers/P1/vat'] = dict(value='включён',confirmation='confirmed',
                                             source='подтверждено до контрольной реплики')
        card['offers'].append(dict(item_id='P2',product=row['second']))
        card['facts']['offers/P2/product'] = dict(value=row['second'],confirmation='confirmed',
                                                  source='вторая позиция до контрольной реплики')
    return card


def groups(meta, load, *, ids=None, limit=None, variants=MODES):
    """При нагрузке 3 группируем одинаковые номера хода из разных карт."""
    if load not in LOADS or not variants or any(v not in MODES for v in variants) or len(set(variants))!=len(variants):
        raise ValueError('Неизвестный вариант или нагрузка')
    lookup = {r['id']:r for r in meta['records']}
    if ids:
        if len(set(ids))!=len(ids) or set(ids)-lookup.keys() or limit is not None:
            raise ValueError('Неверные идентификаторы контрольного фрагмента')
        ordered = [lookup[v] for v in ids]
    else:
        ordered = sorted(lookup.values(),key=lambda r:(r['turn'],r['case']))
        if limit is not None:
            if type(limit) is not int or not 1<=limit<=len(ordered):
                raise ValueError('Выберите непустую часть выборки')
            ordered = ordered[:limit]
    if len(ordered)%load:
        raise ValueError('Для нагрузки 3 необходимы полные тройки')
    for index in range(0,len(ordered),load):
        records = ordered[index:index+load]
        if len({r['case'] for r in records})<load:
            raise ValueError('Для одновременных линий нужны разные карточки')
        order = meta['order'][(index//load)%len(meta['order'])]
        for variant in order:
            if variant in variants:
                yield variant, records


def flags(variant):
    if variant not in tuple(MODES):
        raise ValueError('Неизвестная конфигурация')
    return dict(review=variant!='А', adaptive=variant in 'ДЕ',
                preparation='observe' if variant=='В' else 'active' if variant in 'ГД' else 'off')


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('manifest',type=Path)
    p.add_argument('journal',type=Path)
    p.add_argument('--load',type=int,choices=LOADS,default=1)
    p.add_argument('--variants',default='А')
    p.add_argument('--channel',choices=CHANNELS,default='engine')
    p.add_argument('--archive',type=Path)
    p.add_argument('--cold',action='store_true',help='Первую группу отметить как непрогретую')
    p.add_argument('--stop-on-failure',action='store_true',
                   help='Остановиться после первой группы с потерей, разрывом пары или отказом')
    p.add_argument('--gpu-layers',type=int,default=0)
    p.add_argument('--deadline',type=float,default=35)
    p.add_argument('--plan',action='store_true',help='Показать порядок и длительность без загрузки моделей')
    sub = p.add_mutually_exclusive_group(required=True)
    sub.add_argument('--limit',type=int)
    sub.add_argument('--ids',nargs='+')
    sub.add_argument('--full',action='store_true')
    return p.parse_args()


class Case:
    def __init__(self, path, row, variant, options, environment, cold=False):
        self.row, self.variant, self.settings = row,variant,flags(variant)
        self.wav = options.manifest/row['record']
        q = self.service = Reports(path)
        q.stock = None
        q.voices = ('Дмитрий',)
        self.mid = q.create_manager('Илья', 'agro')['id']
        cid = self.cid = q.create_campaign(self.mid, 'Контрольный разговор', 'agro')['id']
        c = q.campaign(cid)
        c['blocks']['dialogue'].update(confirmation_groups=[['offers.price','offers.vat']],
                                       plan_purpose=row['mode'])
        q.edit_campaign(cid,c['version'],c['name'],c['blocks'])
        c = q.campaign(cid)
        q.publish(cid, q.preview(cid,c['version'],c['manager_version'])['token'], uuid4().hex)
        self.version = q.campaign(cid)['published_version']
        self.view = _publish_state(q,cid,self.version)
        self.plan = training_map(q,cid,self.version,study(row))
        self.replay = None
        policy = synthetic(q.owner,cid,purposes=['turn_review'],extra=['stock'])
        self.context = dict(profile=digest([self.view['profile'],self.plan['manager_version']]),
                            schema=digest(self.plan['schema']), card=digest(self.plan['card']),
                            plan=digest([self.plan['revision'],self.plan['questions'],self.plan['purpose_kind'],
                                         self.plan['config_version'],self.plan['confirmation_groups']]),
                            policy=digest(policy['operations']))
        self.policy = policy
        if options.archive and self.settings['review']:
            self.replay = Replay(options.archive,self.context)
            q.dual = self.replay.provider(path,policy)
        else:
            q.dual = Dual(path,q.owner)
        early = self.settings['preparation'] != 'off'
        preference = 'active' if self.settings['adaptive'] else self.settings['preparation']
        self.speed_revision = configure(q.dual, cid, options.channel, mode=preference,
                                        partial=early, plan=early, text=early,
                                        audio=early, adaptive=self.settings['adaptive'])
        self.trace = Trace(row,channel=options.channel,load=options.load,variant=variant,session=uuid4().hex,
                           attempt=uuid4().hex,profile=self.plan['manager_version'],cold=cold,
                           series='recorded' if options.archive else 'local_only',
                           setup=digest([self.context,environment,row['prior'],row['sha256']]))
        self.quality, self.receiver, self.costs = None, False, {}

    def result(self):
        if self.replay:
            # Статусы сохраняем отдельно от затрат на настоящие отправки.
            self.costs['requested_reviews'] = len(self.replay.events)
            self.costs['late_reviews'] = sum(e['status']=='deadline' for e in self.replay.events)
            for item in self.replay.events:
                self.trace.mark('review_replayed' if item['status'] in ('replayed','observed_error')
                                else 'unpaired_review', reason=item['status'])
        with self.service.db() as db:
            if any(db.execute('SELECT count(*) FROM '+t).fetchone()[0]
                   for t in ('attempt_jobs','attempt_cards','attempts')):
                raise RuntimeError('В учебном режиме создана настоящая попытка')
            if not self.replay and db.execute('SELECT 1 FROM dual_audit WHERE sent=1').fetchone():
                raise RuntimeError('Непредусмотренная отправка')
        return self.trace.snapshot(quality_ok=self.quality,receiver=self.receiver,costs=self.costs)


@contextmanager
def batch(rows, variant, options, environment, cold=False):
    with TemporaryDirectory(dir=options.journal.parent) as tmp:
        yield [Case(Path(tmp)/(row['id']+'.sqlite'),row,variant,options,environment,cold) for row in rows]


def failures(result,row):
    from voice12_measure import measure
    report=measure(result,row)
    flags=[k for k in ('missing_receiver','unserved','word_loss','preempted','false_end',
                       'duplicate','unpaired_review') if report[k]]
    if report['quality'] is False:
        flags.append('rejected')
    if not row['response'] and any(e['event'] in ('first_sent','heard') for e in result['events']):
        flags.append('unexpected_answer')
    return flags


def main():
    options = arguments()
    meta = corpus(options.manifest)
    flow = list(groups(meta, options.load, ids=options.ids, limit=options.limit, variants=options.variants))
    if options.full and options.cold:
        # Холодный запуск на отдельной БД. Ни один участник измеряемой сетки не удаляется.
        flow.insert(0,flow[0])
    if options.plan:
        count=sum(len(group) for _,group in flow)
        cold=options.load if options.cold else 0
        print(json.dumps(dict(batches=len(flow),observations=count,
                 cold_observations=cold,warm_observations=count-cold,
                 channel=options.channel,load=options.load,wav_wall_s=round(sum(max(r['samples']
                 for r in group)/16000 for _,group in flow),3),
                 order=[(mode,[r['id'] for r in rows]) for mode,rows in flow]),ensure_ascii=False))
        return
    if options.archive and not options.archive.is_dir():
        raise FileNotFoundError('Нет архива ответов. Не создаём вымышленные ответы.')
    if options.channel=='engine':
        from voice12_engine import engine as measure
    elif options.channel=='studio':
        from voice12_studio import studio as measure
    else:
        from voice12_browser import browser as measure
    if not 0 < options.deadline <= 180:
        raise ValueError('Неверный предел ожидания')
    with options.journal.open('x') as out, measure(options) as run:
        for index,(mode,rows) in enumerate(flow):
            with batch(rows,mode,options,run.environment,cold=options.cold and not index) as work:
                run(work)
                issues=[]
                for case in work:
                    result=case.result()
                    out.write(json.dumps(result,ensure_ascii=False,allow_nan=False)+'\n')
                    out.flush()
                    if options.stop_on_failure:
                        faults=failures(result,case.row)
                        if faults:
                            issues.append((mode,case.row['id'],faults))
                if issues:
                    raise SystemExit('Остановка после текущей группы: '+json.dumps(issues,ensure_ascii=False))


if __name__ == '__main__':
    main()
