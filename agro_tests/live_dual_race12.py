"""M3 through the actual editor and real DeepSeek. Deliberately overlap two synthetic requests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep, monotonic
from uuid import uuid4
import sys

from agrobot.api_campaigns import Conflict
from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.web import create_app
from dual_support import synthetic


def exercise(path, key):
    service = Reports(path)
    mid = service.create_manager('Илья', 'agro')['id']
    cid = service.create_campaign(mid,'Проверка','agro')['id']
    d = Dual(path,'local',config=synthetic('local',cid,key,purposes=['profile_draft']))
    routes = {route.path.rsplit('/',1)[1]:route.endpoint
              for route in create_app(path,dual=d).routes if '/assistant' in route.path}
    form = routes['assistant'](mid)
    def submit(action, **kw):
        return routes[action](mid,dict(version=form['version'], revision=form['revision'],**kw))
    form = submit('description',description='На вы, коротко, без давления')
    selection = dict(selection=[0],choices=[])
    consent = submit('inspect',**selection)
    def run(event):
        try:
            return submit('generate',**selection, consent=consent,event=event)['proposal']['event']
        except (ValueError,Conflict):
            return None
    one,two = uuid4().hex,uuid4().hex
    with closing(d.connect()) as db, ThreadPoolExecutor(2) as pool:
        a = pool.submit(run,one)
        until = monotonic()+8
        while not db.execute("SELECT 1 FROM dual_audit WHERE sent=1").fetchone():
            if a.done():
                raise RuntimeError('No initial request')
            assert monotonic() < until
            sleep(.002)
        b = pool.submit(run,two)
        outcome = [f.result(timeout=22) for f in (a,b)]
        assert outcome == [None,two],outcome
        current = routes['assistant'](mid)
        assert current['proposal']['event']==two
        assert service.manager(mid)['version']==1
        assert db.execute("SELECT count(*) FROM dual_audit WHERE state='cancelled'").fetchone()[0]==1
        print('M3 unrelated publication unchanged, only latest draft allowed')
        print([tuple(r) for r in db.execute("SELECT state,duration_ms FROM dual_audit ORDER BY id")])


if __name__ == '__main__':
    with TemporaryDirectory() as home:
        exercise(Path(home)/'race.db',sys.stdin.read().strip())
