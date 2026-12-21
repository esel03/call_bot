"""Synthetic inputs into shipped components. Never sends commands to a line or an API."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from zoneinfo import ZoneInfo

from .data_policy import filter_outbound
from .delivery import calculate_timing, update_time
from .funnel import preview
from .imports import ImportStore
from .knowledge import KnowledgeStore
from .lot_fields import agro_schema, correct_lot_field, lot_snapshot
from .migration import migrate_v3
from .publication import PublicationStore
from .registry import PhoneRegistry
from .schema import validate_card
from .storage import connect, migrate


def now():
    return datetime.now(UTC)


def check(value, step):
    if not value:
        raise ValueError(step)


def profiles():
    schema = agro_schema()
    schema['fields'].extend([dict(key='enterprise', type='string', required_before_call=True),
                             dict(key='answer', type='string')])
    funnel = dict(stages=['Б1', 'Б2', 'Б3', 'Б4', 'Б5'], positions_field='offers',
                  busy_rule_id='busy', rules=[
                      dict(rule_id=answer, stage=stage, when=dict(op='eq', field='answer', value=answer))
                      for answer, stage in [('stock', 'Б5'), ('busy', 'Б4'), ('later', 'Б3'),
                                            ('empty', 'Б2')]],
                  refusal_routes={'non_target': dict(rule_id='other', scope='campaign', stage='Б1')})
    rental = dict(fields=[dict(key='delivery_needed', type='boolean'),
                          dict(key='available', type='boolean'),
                          dict(key='items', type='array<object>', fields=[
                              dict(key='model', type='string'),
                              dict(key='days', type='number', required_for_completion=True),
                              dict(key='pickup', type='datetime')])])
    rules = dict(stages=['Поиск', 'Уточнить срок', 'Готово к выдаче'], rules=[
        dict(rule_id='duration', stage='Уточнить срок', when=dict(op='any_null', field='items.days')),
        dict(rule_id='available', stage='Готово к выдаче', when=dict(op='eq', field='available', value=True))])
    changes = dict(managers={}, campaigns={})
    for cid, mid, fields, stages, goal, script, start in [
        ('AG', 'M1', schema, funnel, 'Закупка', 'Есть зерно на продажу?', '09:00'),
        ('RE', 'M2', rental, rules, 'Прокат', 'Какую модель ищете?', '10:00')]:
        did = 'synthetic-' + mid
        profile = dict(identity=dict(name=mid, organization='Демо', position=goal), role=goal,
                       voice='local-' + mid, language='ru', knowledge_base=mid, skills=[],
                       dids=[did], timezone='Europe/Moscow', limit=2)
        blocks = dict(schema=fields, funnel=stages, actions={'tools': []},
                      dialogue=dict(role=goal, goal=goal, script=script, branches={'да': goal},
                                    objections={'позже': 'Когда удобно?'}, knowledge_base=cid),
                      delivery=dict(did=did, line_id='isolated', weight=1, limit=2,
                                    days=list(range(1, 8)), window_start=start, window_end='19:00',
                                    evening_start='18:00',
                                    timezone=profile['timezone'], attempt_limit=2, busy_minutes=5,
                                    no_answer_minutes=9))
        changes['managers'][mid] = dict(expected_version=0, profile=profile)
        changes['campaigns'][cid] = dict(expected_version=0, manager_id=mid, blocks=blocks)
    return changes


def _publish(path):
    changes = profiles()
    versions = {}
    with closing(KnowledgeStore(path)) as kb:
        for mid in changes['managers']:
            versions[mid] = kb.publish('manager', mid, 0, [])
        for cid, text in [('AG', 'Колос'), ('RE', 'Каталог: бур Демо')]:
            versions[cid] = kb.publish('campaign', cid, 0, [dict(
                id=cid, format='markdown', commercial=False, content=text)])
    live = dict(blocked=False, dids=[m['profile']['dids'][0] for m in changes['managers'].values()],
                skills=[], kb_versions=versions)
    with closing(PublicationStore(path)) as pub:
        proposal = pub.preview('local', changes, live)
        check(not proposal['errors'], 'profile')
        receipt = pub.publish('local', 'create', proposal['token'], live)
        check(receipt['status'] == 'config_published', 'publish')
    migrate(path)
    with closing(PublicationStore(path)) as pub, closing(KnowledgeStore(path)) as kb:
        check(receipt == pub.publish('local', 'create', proposal['token'], live), 'replay')
        views = {cid: pub.current('local', cid) for cid in changes['campaigns']}
        # A preview contains manager rows as well as campaign views. Reconstruct both from
        # the reopened store and check every version in the publication receipt.
        managers = {view['manager_id']: {k: view[k] for k in ('manager_id', 'manager_version', 'profile')}
                    for view in views.values()}
        check(managers.keys() == changes['managers'].keys() and
              {**managers, **views} == proposal['effective'], 'reopen')
        check(receipt['versions'] == dict(
            managers={mid: row['manager_version'] for mid, row in managers.items()},
            campaigns={cid: row['config_version'] for cid, row in views.items()}), 'published versions')
        for cid, view in views.items():
            mid = view['manager_id']
            hits = kb.search('бур', manager_id=mid, manager_version=versions[mid],
                             campaign_id=cid, campaign_version=versions[cid])
            check([hit['document_id'] for hit in hits] == (['RE'] if cid == 'RE' else []), 'kb scope')
    return views


def _import(path, view, owner):
    actor = dict(owner_id=owner, campaign_id=view['campaign_id'])
    csv = ('phone,name\n+12025550123,Агро-Юг\n+1 (202) 555-0123,Агро-Юг\n'
           '+12025550124,Нива\n+999000,Ошибка\n')
    with closing(ImportStore(path, now)) as store:
        result = store.preview_import(actor, 'csv', csv, dict(phone='phone', enterprise='name'),
                                      view['blocks']['schema'])
        receipt = store.commit_import(actor, result['import_id'])
        check((receipt['accepted'], receipt['duplicates'], receipt['errors']) == (2, 1, 1), 'csv')
        check(store.commit_import(actor, result['import_id']) == receipt, 'csv replay')
        jobs = store.select_contacts(actor, 'run-' + actor['campaign_id'], receipt['contact_ids'])
        return actor, jobs


def _race(path, views):
    lanes = [_import(path, view, 'local') for view in views.values()]
    peer, peers = _import(path, views['AG'], 'other')
    gate = Barrier(len(lanes), timeout=10)

    def claim(lane):
        actor, jobs = lane
        job = jobs[0]
        view = views[actor['campaign_id']]
        payload = dict(source='selection', job_id=job['job_id'], run_id=job['run_id'],
                       manager_id=view['manager_id'], manager_version=view['manager_version'],
                       config_version=view['config_version'], missing={
                           k: 'before_reservation' for k in ('plan_version', 'reservation_id',
                                                              'reservation_version', 'attempt_id')})
        cmd = dict(command_id='acquire', scope=dict(actor, contact_id=job['contact_id']),
                   occurred_at=now().isoformat(), payload=payload, cause_id=job['job_id'],
                   expected_version=0, kind='claim')
        with closing(PhoneRegistry(path)) as registry:
            gate.wait()
            return actor, cmd, registry.claim(actor, cmd)

    with ThreadPoolExecutor(max_workers=len(lanes)) as workers:
        outcomes = list(workers.map(claim, lanes))
    check(sorted(r['outcome'] for _, _, r in outcomes) == ['applied', 'busy'], 'claim race')
    actor, cmd, receipt = next(item for item in outcomes if item[2]['outcome'] == 'applied')
    with closing(PhoneRegistry(path)) as registry:
        check(registry.claim(actor, cmd) == receipt, 'restart claim')
        history = registry.history(actor, cmd['scope']['contact_id'])
        check(len(history) == 1, 'duplicate claim')
        check(registry.admission(peer, peers[0]['contact_id'])['allowed'], 'peer blocked')
        release = dict(cmd, command_id='stop', kind='release', expected_version=receipt['version'],
                       occurred_at=now().isoformat(), cause_id=receipt['event_id'],
                       payload=dict(cmd['payload'], claim_version=history[0]['claim_version'], banned=True))
        stopped = registry.release(actor, release)
        check(stopped['outcome'] == 'applied' and not stopped['stop_required'], 'ban')
    with closing(PhoneRegistry(path)) as registry:
        check(registry.release(actor, release) == stopped, 'ban replay')
        check(registry.admission(peer, peers[0]['contact_id'])['allowed'], 'owner leak')
        for scope, jobs in lanes:
            _, again = _import(path, views[scope['campaign_id']], 'local')
            check(again[0]['status'] == 'held' and again[0]['reason'] == 'blocked', 'reimport')
            check(again[1]['status'] == 'already_active' and again[1]['job_id'] == jobs[1]['job_id'],
                  'neighbour job')
    with closing(connect(path)) as db:
        check(db.execute('SELECT count(*) FROM active_plans').fetchone()[0] == 4, 'cancel scope')
        check(db.execute('SELECT count(*) FROM attempts').fetchone()[0] == 0, 'extra attempt')
    return dict(acquired=receipt['event_id'], banned=stopped['event_id'], winner=actor['campaign_id'])


def _branches(view):
    schema, funnel = (view['blocks'][k] for k in ('schema', 'funnel'))
    today = now().astimezone(ZoneInfo(view['delivery']['timezone'])).date()
    def slot(days):
        day = (today + timedelta(days=days)).isoformat()
        return dict(confirmed=True, allowed=True, agreed_local_date=today.isoformat(),
                    local_date=day, callback_at=day + 'T15:40:00Z')
    results = {}
    for name, answer, ctx, stage, action in [
        ('Б1', None, dict(refusal_reason='non_target'), 'Б1', 'manager_review'),
        ('Б2', 'empty', {}, 'Б2', 'complete'),
        ('Б3', 'later', dict(slot=slot(1)), 'Б3', 'schedule_date'),
        ('E19', 'busy', dict(hangup=True), 'Б4', 'manager_review'),
        ('E20', 'busy', dict(slot=slot(0)), 'Б4', 'callback_evening'),
        ('Б5', 'stock', dict(busy=True), 'Б5', 'manager_review')]:
        card = dict(enterprise='Демо', answer=answer,
                    offers=[dict(item_id='B', product='ячмень')] if answer == 'stock' else [])
        out = preview(schema, funnel, card, dict(stage='Б2', technical_status='answered', **ctx))
        check((out['stage'], out['next_action']) == (stage, action), name)
        check(out['refusal_status'] == ('refused_non_target' if name == 'Б1' else 'active'), name)
        check(out['plan'] == (dict(next_action=action, callback_at=ctx['slot']['callback_at'])
                              if 'slot' in ctx else None), name)
        if name == 'E19':
            check(out['urgent'] and out['reason'] == 'busy_without_agreed_time', name)
        results[name] = out
    return results


def _lots():
    base = lot_snapshot(dict(card=dict(offers=[dict(item_id='P1'), dict(item_id='P2')],
                                      delivery_rates=[dict(item_id='P2')]), facts={}))
    def price(tables, table, item, amount, ref):
        return correct_lot_field(tables, table_key=table, item_id=item, field='price', replacement=dict(
            value=amount, source=ref, status='confirmed', currency='₽', unit='т'))
    before = price(base, 'offers', 'P2', 14000, 'U1:2/U2')
    before = price(before, 'delivery_rates', 'P2', 700, 'U3')
    before = price(before, 'offers', 'P1', 12000, 'U1:1/U2')
    after = price(before, 'offers', 'P2', 14500, 'U4/U5')
    check(after == price(after, 'offers', 'P2', 14500, 'U4/U5'), 'E18 repeat')
    check(after['offers'][0] == before['offers'][0] and
          after['delivery_rates'] == before['delivery_rates'], 'E18 address')
    value = after['offers'][1]['price']
    check(value['value'] == 14500 and value['source'] == 'U4/U5' and
          value['history'][-1]['value'] == 14000, 'E18 history')
    return value


def _rental(view):
    schema, rules = (view['blocks'][k] for k in ('schema', 'funnel'))
    rows = [dict(item_id='x', model='бур', days=0), dict(item_id='y', model='пила')]
    card = dict(delivery_needed=False, available=True, items=rows)
    checked = validate_card(schema, card)
    check(checked['missing'] == ['items/y/days'] and checked['card']['items'][1]['days'] is None, 'null')
    ctx = dict(technical_status='answered', stage='Поиск')
    partial = preview(schema, rules, checked['card'], dict(ctx, failures=2))
    rows[1]['days'] = 1
    full = preview(schema, rules, card, ctx)
    check(partial['stage'] == 'Уточнить срок' and partial['next_action'] == 'manager_review'
          and full['stage'] == 'Готово к выдаче', 'rental')
    return [partial, full]


def _timing(view):
    settings = dict(version=1, values={})
    changed = update_time(settings, dict(pause_minutes=5, recheck_minutes=7, cross_campaign_minutes=30), 1)
    stamp = now()
    results = []
    for snapshot, minutes, pause in ((settings, 15, 60), (changed, 7, 30)):
        facts = dict(conflict_at=stamp, cross_campaign_ended_at=stamp)
        timing = calculate_timing(view['delivery'], snapshot, facts, stamp)
        check(timing['next_check_at'] == stamp + timedelta(minutes=minutes) and
              timing['dial_not_before'] >= stamp + timedelta(minutes=pause), 'E21 bounds')
        blocked = calculate_timing(view['delivery'], snapshot, dict(facts, forbidden=True), stamp)
        check(blocked['next_check_at'] is None and blocked['dial_not_before'] is None, 'E22')
        results.append({k: timing[k].isoformat() for k in ('next_check_at', 'dial_not_before')})
    return results


def migration_check():
    seed = profiles()
    source = dict(managers=[dict(owner_id='local', manager_id='M1', version=3,
                                 profile=seed['managers']['M1']['profile'])],
                  campaigns=[dict(owner_id='local', campaign_id='AG', manager_id='M1', version=7,
                                  blocks=seed['campaigns']['AG']['blocks'], field_mapping={})],
                  contacts=[], history=[], plans=[], calls=[])
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'transfer.sqlite'
        first = migrate_v3(path, source, issuance_closed=True)
        again = migrate_v3(path, source, issuance_closed=True)
        check(first['status'] == again['status'] == 'applied' and
              first['after'] == again['after'] and first['after'], 'migration replay')
        with closing(PublicationStore(path)) as pub, closing(connect(path)) as db:
            view = pub.current('local', 'AG')
            check((view['manager_version'], view['config_version']) == (3, 7), 'migration scope')
            check(view['blocks'] == source['campaigns'][0]['blocks'], 'migration content')
            check(db.execute('SELECT count(*) FROM attempts').fetchone()[0] == 0, 'migration dial')
        return dict(manager_version=view['manager_version'], config_version=view['config_version'])


def exercise():
    transfer = migration_check()
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'smoke.sqlite'
        migrate(path)
        views = _publish(path)
        for mode in ('LOCAL_ONLY', 'CLOUD_FILTERED', 'CLOUD_SYNTHETIC'):
            decision = filter_outbound(mode, 'dialog_plan', {}, permissions={}, provenance={})
            check(not decision['allowed'] and decision['payload'] == {}, 'export closed')
        return dict(scope='components only', migration=transfer, branches=_branches(views['AG']), lots=_lots(),
                    timing=_timing(views['AG']), rental=_rental(views['RE']), race=_race(path, views))


def startup():
    """Instantiate the real factory twice without opening a network listener or a client."""
    from .web import create_app
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'startup.sqlite'
        migrate(path)
        app = create_app(str(path), owner_id='local')
        routes = app.openapi()['paths']
        check(routes and any('post' in methods for methods in routes.values()), 'web routes')
        views = _publish(path)
        reopened = create_app(str(path), owner_id='local')
        check(routes == reopened.openapi()['paths'], 'web restart')
        with closing(PublicationStore(path)) as pub:
            check(views == {key: pub.current('local', key) for key in views}, 'profile lost')
        return dict(routes=sorted(routes), versions={k: v['config_version'] for k, v in views.items()})
