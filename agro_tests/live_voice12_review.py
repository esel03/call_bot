"""Одна живая синтетическая проверка, затем повтор с новыми адресами и отказ иной реплике."""
import json
from pathlib import Path
import sys
from uuid import uuid4

from agrobot.api_reports import Reports
from agrobot.dual import digest
from agrobot.dual_dialogue import DualDialogue
from agrobot.dual_plan import training_map
from dual_support import synthetic
from voice12_review import Replay, record_reviews


def submit(provider, mapping, cid, text):
    scope = dict(campaign=cid, contact='training', attempt=uuid4().hex,
                 profile=mapping['manager_version'], plan=mapping['revision'], card=mapping['card_version'])
    d = DualDialogue(mapping, scope=scope, dual=provider)
    d.final(text)
    (_, future), = d.jobs.values()
    try:
        # Только в этой проверке изолированного протокола ожидаем результат вне аудиопотока.
        result = future.result(timeout=3)[0]
        return dict(ok=True, proposals=len(result['actions']))
    except (TimeoutError,ValueError) as err:
        return dict(ok=False, reason=str(err) if type(err) is not TimeoutError else 'deadline')
    finally:
        d.close()


def exercise(path, key):
    path.mkdir(mode=0o700,parents=True,exist_ok=False)
    q = Reports(path/'studio.sqlite')
    mid = q.create_manager('Илья', 'agro')['id']
    cid = q.create_campaign(mid,'Учебная','agro')['id']
    q.publish(cid,q.preview(cid,1,1)['token'],uuid4().hex)
    mapping = training_map(q,cid,1,'repeat')
    config = synthetic(q.owner,cid,purposes=['turn_review'],extra=['stock'])
    context = dict(profile=mapping['manager_version'],schema=digest(mapping['schema']),
                   card=digest(mapping['card']),plan=mapping['revision'],policy=digest(config['operations']))
    text = 'Сейчас пятнадцать тысяч рублей за тонну, без НДС.'
    root = path/'archive'
    with record_reviews(q.path,config,key,root,context) as (live,counts):
        actual = submit(live,mapping,cid,text)
    replay = Replay(root,context)
    isolated = replay.provider(q.path,config)
    repeated = submit(isolated,mapping,cid,text)
    wrong = submit(isolated,mapping,cid,'Сейчас нет продукции.')
    changed = Replay(root,dict(context,profile=2))
    other = submit(changed.provider(q.path,config),mapping,cid,text)
    print(json.dumps(dict(live=actual,recorded=counts,replay=repeated,wrong=wrong,
                          version=other,observations=replay.events+changed.events),ensure_ascii=False))
    assert counts['observed']==1 and counts['duplicate']==0 and actual==repeated
    assert [r['status'] for r in replay.events+changed.events]==['replayed','unpaired','unpaired']
    assert not wrong['ok'] and not other['ok']


if __name__ == '__main__':
    credential = sys.stdin.read().strip()
    if not credential:
        raise SystemExit('Ключ запрашивается только для первоначальной записи через стандартный ввод')
    exercise(Path(sys.argv[1]),credential)
