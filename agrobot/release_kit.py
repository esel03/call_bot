"""47–48. Source-only release; no live settings, local paths or runtime records."""

import ast
import importlib.metadata
import io
import json
from pathlib import Path
import re
import sys
import zipfile
import zlib

from .release_contract import (DOCUMENTS, EXCLUSIONS, LOCK, MODEL_LOCK, PINNED, PYTHON, QA_LOCK,
                               SAFE, SPEC, STATIC, asset_names, forbidden, import_references, manifest, sha)

ROOT = Path(__file__).resolve().parents[1]

GUIDE = '''Linux x86_64, CPython 3.11.17, SQLite с JSON, локальный комплект проверенных колёс.
1. Из корня: python -m agrobot.release 47; python -m agrobot.release 48 --build kit.zip
   Распаковать в пустой каталог, перейти в него. Сохранить build_id отправителя.
2. python3.11 -m venv .venv; . .venv/bin/activate
   python -m pip install --no-index --find-links WHEELS -r release.lock
   python -m pip check; python -m agrobot.release 48 --doctor
   Сверить build_id и release.json, не продолжать при отличии. Внешние программы,
   колёса, браузер, голоса, АТС и модели не в архиве. Отдельно после установки release.lock
   доступны зависимости браузерной приёмки в qa.lock и локальных моделей в models.lock.
   Устанавливать их той же командой с --no-index и проверенными колёсами. Для Qwen
   требуется сборка llama-cpp-python с CUDA, для Whisper — совместимые CUDA 12 и cuDNN.
   Файлы голосов, веса и права доступа поставляются отдельно. Сервер по умолчанию
   не подключает голосовые движки. Пример 48 --example описывает вымышленную закрытую
   сеть SIP. Адрес 192.168.10.2 не относится к владельцу и не разрешает соединение.
3. Изолированная сеть, новая синтетическая БД, без рабочих ключей и маршрутов.
   python -m agrobot.release 48 --migrate demo.db
   python -m agrobot.release 48 --serve demo.db --trace first.jsonl
   Открыть http://127.0.0.1:8000/; создать и опубликовать Агро из пяти блоков,
   сохранить версию. Остановить Ctrl+C, повторить обе команды с --trace second.jsonl,
   открыть тот же профиль. Для живой перенастройки и повтора не перезапускать сервер.
   Сохранить журнал установки, экран и версию до и после. Миграция схемы не перенос v3.
4. 48 --mark start --ledger DIR при фактическом старте всего конкурса, затем
   48 --mark submitted --ledger DIR при сдаче. DIR отдельный, сохраняется между сборками.
   Не восстанавливать отсутствующие метки задним числом; нужны независимые свидетельства.
5. python -m agrobot.release 49 --plan; 49 --local; 52 --demo. Числа после ; —
   аргументы того же модуля. 50/51 --plan дают раздельные программы внешних проверок.
   49/50/51/52 --reports DIR сверяют обезличенные результаты. 52 также требует --ledger DIR.
   --format описывает контракт. Неполная проверка: ненулевой выход, не зачёт.
'''


def generated():
    return {'release.lock': LOCK.encode(), 'models.lock': MODEL_LOCK.encode(), 'qa.lock': QA_LOCK.encode(),
            'RUN.txt': GUIDE.encode(), 'example.json': json.dumps(SAFE, sort_keys=True).encode()}


def documents():
    return [SPEC + 'SHA256SUMS', *(SPEC + doc + '-v4.1.md' for doc in DOCUMENTS)]


def contents(root=ROOT):
    root = Path(root)
    if root.is_symlink():
        raise ValueError('link')
    paths = ['requirements.txt', *documents()]
    for folder in ('agrobot', 'agrobot/static', 'spec', 'spec/v4.1'):
        p = root / folder
        if p.is_symlink() or not p.is_dir():
            raise ValueError('missing or linked folder: ' + folder)
    for p in (root / 'agrobot').iterdir():
        if p.is_symlink():
            raise ValueError('link')
        if p.name in ('__pycache__', 'static') and p.is_dir():
            continue
        if not re.fullmatch(r'[A-Za-z_]\w*\.py', p.name, re.ASCII) or not p.is_file():
            raise ValueError('unlisted product file')
        paths.append('agrobot/' + p.name)
    assets = asset_names(p.name for p in (root / 'agrobot/static').iterdir())
    paths.extend('agrobot/static/' + name for name in assets)
    files = {}
    for key in sorted(paths):
        p = root / key
        if p.is_symlink() or not p.is_file():
            raise ValueError('missing source: ' + key)
        files[key] = p.read_bytes()
    # A source checkout has no delivery-only files. Once any of them is present,
    # compute the revision from the installed bytes, never from their templates.
    templates = generated()
    members = [root / name for name in (*templates, 'release.json')]
    if any(p.exists() or p.is_symlink() for p in members):
        if any(p.is_symlink() or not p.is_file() for p in members):
            raise ValueError('incomplete installed kit')
        files.update({name: (root / name).read_bytes() for name in templates})
    else:
        files.update(templates)
    return files


def installed(files, root=ROOT):
    """Only an unpacked, unchanged kit may supply a positive release verdict."""
    root = Path(root)
    if root.is_symlink():
        return False
    expected = generated()
    if any(files.get(k) != data for k, data in expected.items()):
        return False
    expected['release.json'] = json.dumps(manifest(files), sort_keys=True).encode()
    return all(not p.is_symlink() and p.is_file() and p.read_bytes() == data
               for key, data in expected.items() for p in [root / key])


def verify_tables(blob, expected):
    """Compare every exported CSV as delivered, with no extraction or name guessing."""
    if 'contacts.csv' not in expected or len(expected) < 3 or any(
            not re.fullmatch(r'(?:contacts|table-(?:[0-9a-f]{2})+)\.csv', k) for k in expected):
        raise ValueError('incomplete table selection')
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            if sorted(archive.namelist()) != sorted(expected):
                raise ValueError('missing or duplicate CSV')
            for entry in archive.infolist():
                raw = expected[entry.filename].encode('utf-8-sig')
                if (entry.orig_filename != entry.filename or entry.flag_bits & 1
                        or entry.compress_type != zipfile.ZIP_DEFLATED or entry.file_size != len(raw)
                        or archive.read(entry) != raw):
                    raise ValueError('CSV does not match snapshot')
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError) as exc:
        raise ValueError('invalid ZIP') from exc


def export_evidence(folder):
    """Return bindings for actual ZIP/JSON pairs in this evidence directory."""
    from .release_evidence import ERRORS, artifact, decode, read, require
    from .result_export import _dumps, _render, _version
    verified = {}
    for kind in ('csv', 'json'):
        key = 'UI.AC-F-17.' + kind
        try:
            report = decode(read(folder, key + '.json'))
            refs = report['refs']
            owner = decode(artifact(folder, refs['events']))['owner_id']
            raw, archive = artifact(folder, refs['json']), artifact(folder, refs['csv'])
            snap = decode(raw)
            version = snap['snapshot_version']
            require(set(snap) == {'campaign_id','filters','cards','total','limits','snapshot_version'})
            original = {k:v for k,v in snap.items() if k != 'snapshot_version'}
            require(version == _version(owner, _dumps(original)))
            cards = snap['cards']
            require(type(cards) is list and cards and len(cards) <= snap['total'])
            require(all(c['campaign_id'] == snap['campaign_id'] for c in cards))
            require(len({(c['run_id'], c['contact_id']) for c in cards}) == len(cards))
            text, expected = _render(snap)
            require(text.encode('utf-8') == raw)
            verify_tables(archive, expected)
            verified[key] = dict(zip_sha256=sha(archive), json_sha256=sha(raw), count=len(cards),
                                 owner=owner, snapshot_version=version)
        except ERRORS:
            # Missing or malformed files cannot earn a positive verdict.
            continue
    return verified


def _check_inventory(files, errors):
    expected = generated()
    assets = {'agrobot/static/' + name for name in STATIC}
    allowed = {'requirements.txt', *assets, *documents(), *expected}
    for path in sorted(allowed - files.keys()):
        errors.append('missing: ' + path)
    for path in files.keys() - allowed:
        if not re.fullmatch(r'agrobot/[A-Za-z_]\w*\.py', path, re.ASCII):
            errors.append('unlisted source: ' + path)
    for path, body in expected.items():
        if files.get(path) != body:
            errors.append('changed: ' + path)
    for key in assets:
        if not files.get(key, b'').strip():
            errors.append('empty asset: ' + key)
    html = files.get('agrobot/static/index.html', b'')
    if b'/static/app.js' not in html or b'/static/style.css' not in html:
        errors.append('unlinked web assets')
    checksums = files.get(SPEC + 'SHA256SUMS', b'').decode().splitlines()
    actual = [sha(files[key]) + '  ' + key.removeprefix(SPEC)
              for key in documents()[1:] if key in files]
    if sorted(checksums) != sorted(actual):
        errors.append('document checksum mismatch')


def audit(files):
    names = set(PINNED)
    errors = []
    _check_inventory(files, errors)
    modules = {Path(key).stem for key in files if key.endswith('.py')}
    for name in ('storage', 'publication', 'imports', 'migration', 'release', 'release_contract', 'web'):
        if name not in modules:
            errors.append('missing: ' + name)
    for line in files.get('requirements.txt', b'').decode().splitlines():
        line = line.partition('#')[0].strip()
        if line:
            names.add(line.partition('==')[0])
            if line not in LOCK.splitlines():
                errors.append('unlocked requirement')
    known = {name.replace('-', '_') for name in PINNED} | {'phonenumbers', 'multipart', 'agrobot'}
    for key, data in files.items():
        if not key.endswith('.py'):
            continue
        names.add(Path(key).stem)
        tree = ast.parse(data, filename=key)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                # Declarations of required settings and HTTP routes, not domain values.
                fn = node.func
                if isinstance(fn, ast.Attribute) and (fn.attr == 'getenv' or (
                        fn.attr in ('get', 'post', 'put', 'patch', 'delete', 'add_api_route')
                        and getattr(fn.value, 'id', '') in ('app', 'router'))):
                    names.add(str(node.args[0].value))
            if (isinstance(node, ast.Subscript) and getattr(node.value, 'attr', '') == 'environ'
                    and isinstance(node.slice, ast.Constant)):
                names.add(str(node.slice.value))
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if (key, node.name) != ('agrobot/resources.py', 'PromiseForecast'):
                    names.add(node.name)
        try:
            dependencies = list(import_references(tree))
        except ValueError as exc:
            errors.append(key + ': ' + str(exc))
            continue
        optional = {'agrobot/qwen_batch.py': {'llama_cpp', 'numpy'},
                    'agrobot/qwen.py': {'llama_cpp'}, 'agrobot/api_studio.py': {'piper_tts', 'faster_whisper'},
                    'agrobot/voice_experiment_models.py': {'piper_tts', 'faster_whisper', 'numpy'}}
        for module, indent in dependencies:
            names.add(module)
            base, _, sub = module.partition('.')
            if indent and base in optional.get(key, ()):
                continue
            if base not in sys.stdlib_module_names | known:
                errors.append('unknown: ' + base)
            if base == 'agrobot' and sub and sub.split('.')[0] not in modules:
                errors.append('missing: ' + sub)
    hits = forbidden(names)
    return dict(errors=sorted(set(errors)), excluded={k: hits.get(k, []) for k in EXCLUSIONS},
                clean=not errors and not hits)


def build(path, files):
    report = manifest(files)
    if not audit(files)['clean']:
        raise ValueError('incomplete kit')
    with zipfile.ZipFile(path, 'x') as out:
        for key, data in sorted(files.items()):
            out.writestr(zipfile.ZipInfo(key), data)
        out.writestr(zipfile.ZipInfo('release.json'), json.dumps(report, sort_keys=True))
    return report


def doctor(files, root=ROOT):
    from .sip_stand import validate_stand
    validate_stand(SAFE['stand'])
    report = audit(files)
    errors = report['errors']
    errors.extend(k for k, entries in report['excluded'].items() if entries)
    if sys.implementation.name != 'cpython' or sys.version_info[:3] != PYTHON:
        errors.append('CPython 3.11.17')
    for name, pin in PINNED.items():
        try:
            if importlib.metadata.version(name) != pin:
                errors.append(name)
        except importlib.metadata.PackageNotFoundError:
            errors.append(name)
    for name in (*generated(), 'release.json'):
        p = root / name
        expected = json.dumps(manifest(files), sort_keys=True).encode() if name == 'release.json' else generated()[name]
        if p.is_symlink() or not p.is_file() or p.read_bytes() != expected:
            errors.append(name)
    return errors


def serve(db_path, trace, build_id):
    import uvicorn
    from .release_demo import Trace
    from .web import create_app
    from .storage import migrate
    migrate(db_path)
    app = create_app(db_path, owner_id=SAFE['owner_id'])
    with trace.open('x', encoding='utf8') as stream:
        uvicorn.run(Trace(app, stream, build_id), host=SAFE['host'], port=SAFE['port'],
                    workers=1, access_log=False, proxy_headers=False)
