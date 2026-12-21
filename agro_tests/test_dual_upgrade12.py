"""ВР-01. Открыть настоящие старые базы только из воспроизведённых версий приложения."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase

from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.speed_settings import configure,read_settings

LEGACY='''from agrobot.api_reports import Reports
from pathlib import Path
from uuid import uuid4
import json,sys
q=Reports(Path(sys.argv[1]))
if sys.argv[2]=='create':
    mid=q.create_manager('Илья','agro')['id']
    profile=q.manager(mid)['profile']
    profile['instructions']='На вы, без давления, без обещаний'
    q.edit_manager(mid,1,profile)
    cid=q.create_campaign(mid,'Учебная','agro')['id']
    c=q.campaign(cid)
    q.publish(cid,q.preview(cid,c['version'],c['manager_version'])['token'],uuid4().hex)
else:
    mid,cid=sys.argv[3:]
print(json.dumps([q.manager(mid),q.campaign(cid)],sort_keys=True))
'''


def backup(source,destination):
    with closing(sqlite3.connect(source)) as src,closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
        if dst.execute('PRAGMA integrity_check').fetchall()!=[('ok',)] or dst.execute('PRAGMA foreign_key_check').fetchall():
            raise AssertionError('База не прошла проверку после переноса')


class Upgrade(TestCase):
    def check_version(self,revision):
        root=Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as tmp:
            home=Path(tmp)
            data=subprocess.check_output(['git','archive','--format=tar',revision,'agrobot'],cwd=root)
            with tarfile.open(fileobj=BytesIO(data)) as archive:
                for m in archive:
                    if not m.isfile():
                        continue
                    target=(home/m.name).resolve()
                    target.relative_to(home)
                    target.parent.mkdir(parents=True,exist_ok=True)
                    target.write_bytes(archive.extractfile(m).read())
            def old(db,*args):
                raw=subprocess.check_output([sys.executable,'-EB','-c',LEGACY,str(db),*args],cwd=home)
                return json.loads(raw)
            path=home/'pilot.sqlite'
            saved=home/'prior.sqlite'
            restored=home/'restored.sqlite'
            manager,campaign=old(path,'create')
            mid,cid=manager['id'],campaign['id']
            backup(path,saved)
            current=Reports(path)
            dual=Dual(path,current.owner)
            self.assertEqual(current.manager(mid),manager)
            self.assertEqual(current.campaign(cid),campaign)
            caps=dict(qwen=True,piper=True,partial=True)
            self.assertFalse(read_settings(dual,cid,'studio',caps)['enabled'])
            configure(dual,cid,'studio',mode='observe',partial=True,text=True)
            self.assertTrue(read_settings(dual,cid,'studio',caps)['enabled'])
            configure(dual,cid,'studio',mode='off')
            self.assertEqual(old(path,'read',mid,cid),[manager,campaign])
            backup(saved,restored)
            self.assertEqual(old(restored,'read',mid,cid),[manager,campaign])
            with closing(sqlite3.connect(restored)) as db:
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='speed_preferences'").fetchone())

    def test_pre_provider(self):
        self.check_version('59b30b2')

    def test_previous_dual(self):
        self.check_version('cc56d001b27cec5aca258092c72a0dfd8d1a6cd2')
