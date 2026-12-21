"""Pure distribution rules shared by the kit builder, registry and evidence validators."""

import ast
import hashlib
import json
import re

SPEC = 'spec/v4.1/'
PYTHON = (3, 11, 17)
DOCUMENTS = ('01-register', '03-core', 'coverage', 'acceptance', 'PRD', 'review', 'status')
STATIC = ('app.js', 'index.html', 'style.css')
PINNED = {
    'annotated-doc': '0.0.7',
    'annotated-types': '0.8.0',
    'anyio': '4.16.0',
    'click': '8.5.1',
    'fastapi': '0.168.3',
    'h11': '0.16.0',
    'idna': '3.22',
    'opentelemetry-api': '1.46.2',
    'phonenumberslite': '9.0.45',
    'pydantic': '2.14.4',
    'pydantic-core': '2.50.5',
    'python-multipart': '0.0.37',
    'starlette': '1.11.2',
    'typing-extensions': '4.16.0',
    'typing-inspection': '0.4.5',
    'uvicorn': '0.58.0',
    'websockets': '17.4',
}
QA = {
    'greenlet': '3.5.6',
    'playwright': '1.66.1',
}
MODELS = {
    'av': '18.1.1',
    'ctranslate2': '4.9.4',
    'diskcache': '5.6.4',
    'faster-whisper': '1.2.1',
    'filelock': '4.7.0',
    'flatbuffers': '26.12.11',
    'fsspec': '2026.9.0',
    'hf-xet': '1.8.2',
    'httpcore2': '2.18.1',
    'httpx2': '2.18.1',
    'huggingface-hub': '2.8.0',
    'jinja2': '3.1.6',
    'llama-cpp-python': '0.3.37',
    'markupsafe': '3.0.4',
    'numpy': '2.4.6',
    'nvidia-cublas-cu12': '12.9.3.13',
    'nvidia-cuda-nvrtc-cu12': '12.9.86',
    'nvidia-cuda-runtime-cu12': '12.9.79',
    'nvidia-cudnn-cu12': '9.29.0.40',
    'onnxruntime': '1.32.0',
    'packaging': '26.4',
    'piper-tts': '1.9.2',
    'protobuf': '7.37.1',
    'pyyaml': '6.0.5',
    'tokenizers': '0.23.3',
    'tqdm': '4.70.2',
    'truststore': '0.10.5',
}


def _lock(items):
    return ''.join(f'{name}=={ver}\n' for name, ver in sorted(items.items()))


LOCK = _lock(PINNED)
QA_LOCK = _lock(QA)
MODEL_LOCK = _lock(MODELS)
SAFE = dict(owner_id='local', host='127.0.0.1', port=8000, workers=1,
            cloud='LOCAL_ONLY', adr003=False, external_route=False, permissions=[],
            stand=dict(extension='1001', ari_bind='127.0.0.1', sip_bind='192.168.10.2',
                       rtp_bind='192.168.10.2', media_url='ws://127.0.0.1:9001/media',
                       app='agrobot', connection='agrobot-media', format='slin16', external_route=False))


# Match declared components, not data such as delivery_rates/P2 or admission forecasts.
EXCLUSIONS = {
    'R-140': 'billing|billings|биллинг', 'R-141': 'tariffs?|pricing_plans?|тарифы',
    'R-142': 'roi|return_on_investment', 'R-143': 'rbac|role_based_access',
    'R-144': 'multi_?tenan(?:t|cy)|tenants?|tenancy|мультитенантность',
    'R-145': '1[cс]|one_?c|onec|1с', 'R-146': 'messengers?|telegram|whatsapp|viber|мессенджеры',
    'R-147': 'qa_scor(?:e|ing)|industrial_qa|промскоринг', 'R-148': 'bpmn|bpmn_editor',
    'M-02/duration': 'forecast|duration_forecast|predict_duration|прогноз_длительности',
    'M-02/scale': 'auto_?scal(?:e|ing|er)|автомасштабирование',
    'M-02/skills': 'skills?_library|skills?_marketplace|plugin_skills|библиотека_навыков',
    'M-02/managers': 'multi_?managers?|campaign_managers|manager_ids',
    'M-02/rights': 'org(?:anization)?_(?:access|rights|permissions|roles)|org_acl',
}


def forbidden(names):
    found = {}
    for name in names:
        value = re.sub(r'([a-z])([A-Z])', r'\1_\2', name).casefold().replace('-', '_')
        for rule, pattern in EXCLUSIONS.items():
            if re.search(r'(?:^|[\W_])(?:' + pattern + r')(?:$|[\W_])', value):
                found.setdefault(rule, set()).add(name)
    return {key: sorted(values) for key, values in found.items()}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def manifest(files):
    hashes = {key: sha(data) for key, data in files.items()}
    return dict(build_id=sha(json.dumps(hashes, sort_keys=True).encode()), files=hashes)


def asset_names(names):
    """The UI uses exactly these three first-party assets."""
    if sorted(names) != list(STATIC):
        raise ValueError('incomplete or unexpected static assets')
    return list(STATIC)


def import_references(tree):
    """Read static dependency declarations, retaining local vs mandatory imports."""
    dynamic = {'__import__', 'import_module'}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ('builtins', 'importlib'):
            dynamic.update(a.asname or a.name for a in node.names if a.name in dynamic)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level > 1:
                raise ValueError('outside package')
            if node.level == 1 and node.module:
                modules = ['agrobot.' + node.module]
            elif node.level == 1 or node.module == 'agrobot':
                modules = ['agrobot.' + a.name for a in node.names]
            else:
                modules = [node.module]
        elif isinstance(node, ast.Call) and (getattr(node.func, 'id', '') in dynamic or
                                             getattr(node.func, 'attr', '') in dynamic):
            if not node.args or not isinstance(node.args[0], ast.Constant) or type(node.args[0].value) is not str:
                raise ValueError('dynamic import')
            modules = [node.args[0].value]
        else:
            continue
        for module in modules:
            yield module, node.col_offset


def module_imports(source):
    return [name for name, _ in import_references(ast.parse(source))]
