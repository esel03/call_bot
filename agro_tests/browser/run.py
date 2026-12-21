"""Launch Chromium against temporary, executor-free Agrobot instances only."""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

import uvicorn

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from agrobot.web import create_app


def run_case(work, case):
    database = work / ('queue-stress.sqlite' if case == 'stress' else case + '.sqlite')
    if case == 'stress':
        subprocess.run([sys.executable, '-IB', HERE / 'queue-stress-prepare.py', 'prepare'], cwd=work, check=True)
    elif case != 'creation':
        shutil.copyfile(work / 'rich2.sqlite', database)
    app = create_app(database, executor=None, allow_training=False, allow_stock=False)
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, access_log=False, log_level='warning'))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(250):
                if server.started:
                    break
                if not thread.is_alive():
                    raise RuntimeError('Сервер остановлен')
                time.sleep(.02)
            else:
                raise TimeoutError('Сервер не запустился')
            script = 'queue' if case == 'stress' else case
            cmd = ['node', HERE / f'check-{script}.cjs']
            if case == 'stress':
                cmd.append('stress')
            env = dict(os.environ, AGRO_TEST_PORT=str(port), AGRO_TEST_PYTHON=sys.executable)
            subprocess.run(cmd, check=True, cwd=work, env=env, timeout=300)
            if case == 'results':
                with zipfile.ZipFile(work / 'qa-export.zip') as archive:
                    assert archive.testzip() is None
                    assert 'contacts.csv' in archive.namelist()
                    names = [name for name in archive.namelist() if name.startswith('table-')]
                    assert len(names) == 1
                    rows = archive.read(names[0]).decode('utf-8-sig').splitlines()
                    assert len(rows) == 3 and 'lot-1' in rows[1] and 'lot-2' in rows[2]
        finally:
            server.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise RuntimeError('Локальный сервер не завершился')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=['results', 'editor', 'queue', 'stress', 'creation'])
    parser.add_argument('--output', type=Path, help='Новая папка для протоколов без БД и содержимого запросов')
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='agrobot-browser-') as name:
        work = Path(name)
        env = subprocess.check_output([sys.executable, '-IB', HERE / 'seed.py', work / 'rich2.sqlite'])
        (work / 'seed.json').write_text(json.dumps(json.loads(env)), encoding='utf-8')
        (work / 'contacts.csv').write_text('Предприятие,Телефон\nПоле,+12025550190\nЛес,8987654\n'
                                            'Сад,123\nДвор,нет номера\n', encoding='utf-8-sig')
        for case in ([args.case] if args.case else ['results', 'editor', 'queue', 'stress', 'creation']):
            run_case(work, case)
            if args.output:
                for file in ('report-qa.json', 'editor-qa.json', 'queue-qa.json', 'queue-stress.json', 'creation-qa.json'):
                    if (work / file).exists():
                        shutil.copyfile(work / file, args.output / file)


if __name__ == '__main__':
    main()
