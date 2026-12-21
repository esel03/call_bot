"""Веб-интерфейс одного владельца на закрытом loopback. Набор номера не выполняется."""

import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import re
import secrets
import sqlite3

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response

from .api_campaigns import Conflict, PublicationConflict, now
from .api_reports import Reports


_STATIC = Path(__file__).resolve().parent / 'static'
_C = '/api/campaigns/{cid}'
_HOST = re.compile(r'(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?', re.I)


def _error(status, message, path=''):
    return JSONResponse({'detail': {'message': message, 'path': path}}, status_code=status)


def _body(body, required, optional=()):
    missing = set(required) - body.keys()
    extra = body.keys() - set(required) - set(optional)
    if missing or extra:
        raise ValueError(f'{sorted(missing or extra)[0]}: проверьте поля запроса')
    return body


def _studio_body(request, body, required, optional=()):
    # The browser preserves the original JSON contract. Direct clients may use a body field.
    data = _body(body, required, (*optional, 'studio_session'))
    sessions = request.headers.getlist('x-studio-session')
    if not sessions:
        return data
    if len(sessions) != 1 or data.get('studio_session', sessions[0]) != sessions[0]:
        raise ValueError('studio_session: неоднозначный идентификатор сеанса')
    from .api_studio import _studio_session
    return dict(data, studio_session=_studio_session(sessions[0]))


def create_app(db_path, *, owner_id='local', dids=None, lines=None, skills=None, studio=None, allow_training=False,
               allow_stock=False, executor=None, dual=None, dual_config=None, integration=None):
    """Файл SQLite, идентификатор владельца и разрешения задаёт доверенный процесс."""
    if str(db_path) == ':memory:':
        raise ValueError('Требуется файл базы данных')
    service = Reports(db_path, owner_id, dids=dids, lines=lines, skills=skills)
    if executor is not None:
        from .autonomous import AutonomousQueue
        if (type(executor) is not AutonomousQueue or executor.owner != owner_id
                or executor.path != Path(db_path).resolve(strict=True)):
            raise ValueError('Исполнитель другой базы или другого владельца')
    if integration is None:
        from .api_studio import LocalStudio, StudioUnavailable
        from .dual import Dual
        if dual is not None and dual_config is not None:
            raise ValueError('Укажите один источник разрешений')
        bound = getattr(executor, '_dual', None)
        if dual is None and dual_config is None:
            dual = bound
        if dual is None:
            dual = Dual(db_path, owner_id, config=dual_config)
        if (type(dual) is not Dual or dual.owner != owner_id or dual.path != Path(db_path).resolve()
                or bound is not None and bound is not dual):
            raise ValueError('Второй контур другого владельца или базы')
        if executor is not None:
            executor._dual = dual
        service.dual = dual
        if studio is None:
            studio = LocalStudio()
        if not isinstance(studio, LocalStudio):
            raise TypeError('Нужны локальные движки')
        service.voices = tuple(studio.capabilities()['voices'])
    else:
        service.dual = None
        service.voices = tuple(integration.capabilities()['voices'])
        if studio is not None or allow_training or allow_stock or dual is not None or dual_config is not None:
            raise ValueError('Legacy studio options are unavailable in the integrated profile')
    training = None
    if allow_training is True:
        from .api_training import Training
        if not all(studio.capabilities()[name] for name in ('llm', 'asr', 'tts')):
            raise StudioUnavailable('Для учебного режима нужны локальные голосовые модели')
        training = Training(service, studio)
    stock = None
    if allow_stock is True:
        from .api_studio_stock import StockDesk
        stock = StockDesk(service, studio)
    service.stock = stock

    def campaign_view(c):
        return stock.describe(c) if stock is not None and c['template'] == 'rental' else c

    csrf = secrets.token_urlsafe(32)
    started_at = now().isoformat()

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()

        async def monitor():
            while not stop.is_set():
                try:
                    await asyncio.to_thread(service.timers)
                except (sqlite3.Error, ValueError):
                    logging.getLogger(__name__).error('Не удалось пересчитать таймеры очереди')
                try:
                    await asyncio.wait_for(stop.wait(), 3)
                except TimeoutError:
                    pass

        if stock is not None:
            await stock.start()
        task = asyncio.create_task(monitor())
        try:
            if executor is None:
                yield
            else:
                async with executor.lifespan(app):
                    yield
        finally:
            stop.set()
            await task
            if training is not None:
                training.close()
            if stock is not None:
                await stock.close()

    app = FastAPI(title='Агробот', docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware('http')
    async def guard(request: Request, call_next):
        headers = request.headers
        host = headers.get('host', '')
        # A link from another site can open an authenticated manager document.
        # The integration dispatch has already checked its Basic/cookie access.
        navigable_page = (request.method == 'GET'
                          and headers.get('sec-fetch-mode') == 'navigate'
                          and headers.get('sec-fetch-dest') == 'document'
                          and ((integration is not None and request.url.path == '/')
                               or (getattr(app.state, 'public_demo', False)
                                   and request.url.path in ('/', '/phone-test/'))))
        extra_hosts = integration.allowed_hosts if integration is not None else ()
        accepted_origins = (None, request.url.scheme + '://' + host)
        if host in extra_hosts:
            accepted_origins += ('https://' + host,)
        if (not (_HOST.fullmatch(host) or host in extra_hosts) or not request.client or request.client.host not in ('127.0.0.1', '::1')
                or (not navigable_page and headers.get('sec-fetch-site', 'none') not in ('none', 'same-origin'))
                or headers.get('origin') not in accepted_origins):
            return _error(403, 'Доступ разрешён только с локального адреса приложения')
        if request.method not in ('GET', 'HEAD'):
            if not secrets.compare_digest(headers.get('x-csrf-token', '').encode(), csrf.encode()):
                return _error(403, 'Обновите страницу для подтверждения запроса', 'csrf')
            if headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
                return _error(415, 'Требуется JSON')
            length = headers.get('content-length', '')
            if not re.fullmatch('[0-9]{1,8}', length) or int(length) > 8 * 1024 * 1024:
                return _error(413, 'Превышен размер запроса')
        response = await call_next(request)
        response.headers.update({
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer', 'Cross-Origin-Resource-Policy': 'same-origin',
            'Content-Security-Policy': "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                                       "object-src 'none'; img-src 'self' data:; media-src 'self' blob:; "
                                       "style-src 'self' 'unsafe-inline'; form-action 'self'",
        })
        return response

    if integration is None:
        @app.exception_handler(StudioUnavailable)
        async def unavailable(request, exc):
            return _error(503, 'Локальная модель недоступна или её результат не прошёл проверку', 'studio')

    @app.exception_handler(PermissionError)
    @app.exception_handler(KeyError)
    async def inaccessible(request, exc):
        return _error(404, 'Объект не найден или недоступен')

    @app.exception_handler(sqlite3.Error)
    async def database_error(request, exc):
        return _error(409, 'Операцию с реестром не удалось завершить. Обновите данные')

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(OverflowError)
    @app.exception_handler(TypeError)
    @app.exception_handler(AttributeError)
    async def bad_request(request, exc):
        return _error(422, 'Проверьте типы и состав полей запроса')

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        message = str(exc)[:280] or 'Некорректные данные'
        if isinstance(exc, PublicationConflict):
            return JSONResponse({'detail': {'message': message, 'path': 'token', 'status': exc.status}},
                                status_code=409)
        path = message.partition(':')[0].strip()
        if path.startswith(('dialogue.', 'schema.', 'funnel.', 'actions.', 'delivery.')):
            path = 'blocks.' + path
        elif path.startswith('identity.'):
            path = 'profile.' + path
        if not re.fullmatch(r'[\w.\[\]/-]{1,140}', path):
            path = ''
        return _error(409 if isinstance(exc, Conflict) else 422, message, path)

    @app.get('/')
    def index():
        return FileResponse(_STATIC / ('manager.html' if integration is not None else 'index.html'))

    @app.get('/static/{name}')
    def asset(name: str):
        if name.endswith('.woff2'):
            from .ui_fonts import FONTS
            if name not in FONTS:
                raise PermissionError
            return Response(FONTS[name], media_type='font/woff2')
        allowed = ('app.js', 'style.css')
        if integration is None:
            allowed += ('dual_profile.js', 'dual_profile.css', 'dual_settings.js', 'dual_settings.css',
                        'speed_settings.js', 'speed_settings.css')
        if name not in allowed:
            raise PermissionError
        return FileResponse(_STATIC / name)

    @app.get('/api/tree')
    def tree():
        paths = {getattr(route, 'path', None) for route in app.routes}
        capabilities = dict(integration.capabilities() if integration is not None else studio.capabilities(),
                            browser_phone=_C + '/browser-phone' in paths,
                            public_demo=getattr(app.state, 'public_demo', False),
                            training=training is not None, stock=stock is not None)
        return dict(service.tree(), csrf=csrf, started_at=started_at, studio=capabilities)

    @app.post('/api/managers')
    def create_manager(body: dict):
        return service.create_manager(**_body(body, ('name', 'template'), ('profile', 'command_id')))

    @app.get('/api/managers/{mid}')
    def manager(mid: str):
        return service.manager(mid)

    @app.put('/api/managers/{mid}')
    def edit_manager(mid: str, body: dict):
        _body(body, ('version', 'profile'))
        return service.edit_manager(mid, body['version'], body['profile'])

    @app.post('/api/managers/{mid}/campaigns')
    def create_campaign(mid: str, body: dict):
        return campaign_view(service.create_campaign(mid, **_body(body, ('name', 'template'), ('command_id',))))

    @app.get(_C)
    def campaign(cid: str):
        return campaign_view(service.campaign(cid))

    @app.put(_C)
    def edit_campaign(cid: str, body: dict):
        _body(body, ('version', 'name', 'blocks'))
        return campaign_view(service.edit_campaign(cid, body['version'], body['name'], body['blocks']))

    @app.post(_C + '/preview')
    def preview(cid: str, body: dict):
        _body(body, ('version', 'manager_version'), ('field_mapping', 'manager_id'))
        return service.preview(cid, body['version'], body['manager_version'], body.get('field_mapping'),
                               body.get('manager_id'))

    @app.post(_C + '/publish')
    def publish(cid: str, body: dict):
        return campaign_view(service.publish(cid, **_body(body, ('token', 'command_id'))))

    @app.get(_C + '/knowledge')
    def knowledge(cid: str):
        return service.knowledge(cid)

    @app.post(_C + '/restore-draft')
    def restore_draft(cid: str, body: dict):
        _body(body, ('version', 'knowledge_version', 'target'))
        return campaign_view(service.restore_draft(cid, body['version'], body['knowledge_version'], body['target']))

    @app.post(_C + '/knowledge')
    def save_knowledge(cid: str, body: dict):
        _body(body, ('version', 'documents'))
        return service.save_knowledge(cid, body['version'], body['documents'])

    @app.post(_C + '/knowledge/search')
    def search(cid: str, body: dict):
        return service.search(cid, **_body(body, ('query',), ('commercial', 'source_id')))

    @app.post(_C + '/simulate')
    def preview_card(cid: str, body: dict):
        return service.preview_card(cid, **_body(body, ('card',), ('failures',)))

    @app.post(_C + '/import/preview')
    def preview_import(cid: str, body: dict):
        return service.preview_import(cid, **_body(body, ('source', 'text', 'mapping')))

    @app.post(_C + '/import')
    def commit_import(cid: str, body: dict):
        return service.commit_import(cid, **_body(body, ('import_id',)))

    @app.get(_C + '/queue')
    def queue(cid: str, run_id: str | None = None):
        return service.queue(cid, run_id)

    @app.post(_C + '/time')
    def update_time(cid: str, body: dict):
        _body(body, ('version', 'values'))
        return service.update_time(cid, body['version'], body['values'])

    @app.post(_C + '/commands')
    def command(cid: str, body: dict):
        return service.command(cid, body)

    @app.get(_C + '/statistics')
    def statistics(cid: str, request: Request):
        return service.statistics(cid, request.query_params.multi_items())

    @app.get(_C + '/results')
    def results(cid: str, request: Request):
        return service.results(cid, request.query_params.multi_items())

    @app.get(_C + '/export')
    def export(cid: str, request: Request):
        data, mime, filename = service.export(cid, request.query_params.multi_items())
        return Response(data, media_type=mime, headers={'Content-Disposition': f'attachment; filename="{filename}"'})

    @app.get(_C + '/refusals')
    def refusals(cid: str, run_id: str | None = None):
        return service.refusals(cid, run_id or None)

    @app.get(_C + '/attempts')
    def attempts(cid: str, contact_id: int | None = None, run_id: str | None = None):
        return service.history(cid, contact_id, run_id)

    @app.get(_C + '/attempts/{aid}')
    def detail(cid: str, aid: str):
        return service.detail(cid, aid)

    @app.get(_C + '/attempts/{aid}/sources/{source_id}')
    def source(cid: str, aid: str, source_id: str):
        return service.source(cid, aid, source_id)

    @app.get(_C + '/attempts/{aid}/audio/{track_id}')
    def audio(cid: str, aid: str, track_id: str, request: Request):
        code, headers, body, mime = service.audio(cid, aid, track_id, request.headers.get('range'))
        return Response(body, status_code=code, media_type=mime, headers=headers)

    if integration is not None:
        app.state.reports = service

        @app.post('/api/managers/{mid}/voice')
        async def integrated_voice(mid: str, body: dict):
            _body(body, ('version',), ('text', 'campaign_id', 'config_version', 'manager_version'))
            data = await integration.preview_voice(service, mid, body)
            return Response(data, media_type='audio/wav')

        @app.get('/api/diagnostics')
        async def diagnostics():
            return await integration.diagnostics()

        @app.get(_C + '/test-results/{aid}')
        def test_result(cid: str, aid: str):
            service.campaign(cid)
            return integration.test_result(cid, aid)

        @app.get(_C + "/test-results/{aid}/audio/{track}")
        def test_audio(cid: str, aid: str, track: str):
            service.campaign(cid)
            return FileResponse(integration.test_audio(cid, aid, track), media_type="audio/wav")

        return app

    @app.post('/api/managers/{mid}/voice')
    def voice(mid: str, body: dict):
        _body(body, ('version',), ('text', 'campaign_id', 'config_version', 'manager_version'))
        data, headers = studio.voice_result(service, mid, **body)
        return Response(data, media_type='audio/wav', headers=headers)

    @app.post(_C + '/transcribe')
    def transcribe(cid: str, body: dict):
        return studio.transcribe(service, cid, **_body(body, ('wav',)))

    @app.post(_C + '/dialogue')
    def dialogue(cid: str, body: dict, request: Request):
        return studio.dialogue(service, cid, **_studio_body(request, body, ('config_version', 'text'),
            ('history', 'request_id', 'price_approval', 'check_stock', 'rental_session', 'rental_version',
             'rehearsal', 'manager_version', 'collection_id', 'collection_version', 'correction')))

    @app.post(_C + '/prices/preview')
    def preview_prices(cid: str, body: dict, request: Request):
        return studio.prices.preview(service, cid, **_studio_body(request, body, ('config_version', 'source_id')))

    @app.post(_C + '/prices/confirm')
    def confirm_prices(cid: str, body: dict, request: Request):
        return studio.prices.confirm(service, cid, **_studio_body(request, body, ('token', 'confirm')))

    @app.post(_C + '/prices/revoke')
    def revoke_prices(cid: str, body: dict, request: Request):
        return studio.prices.revoke(service, cid, **_studio_body(request, body, ('price_approval',)))

    @app.post(_C + '/collection/voice')
    def voice_source(cid: str, body: dict):
        data, headers = studio.conversations.voice(studio, service, cid,
            **_body(body, ('collection_id', 'collection_version', 'config_version', 'request_id')))
        return Response(data, media_type='audio/wav', headers=headers)

    @app.post(_C + '/prices/voice')
    def voice_prices(cid: str, body: dict, request: Request):
        data, headers = studio.prices.voice(service, cid,
            **_studio_body(request, body, ('price_approval', 'request_id')))
        return Response(data, media_type='audio/wav', headers=headers)

    @app.post(_C + '/dialogue/cancel')
    def cancel(cid: str, body: dict, request: Request):
        return studio.cancel(service, cid, **_studio_body(request, body, ('request_id',)))

    if stock is not None:
        @app.post(_C + '/stock/preview')
        def preview_stock(cid: str, body: dict):
            return stock.preview(cid, **_body(body, ('version', 'items')))

        @app.post(_C + '/stock/confirm')
        def confirm_stock(cid: str, body: dict):
            return stock.confirm(cid, **_body(body, ('token', 'confirm')))

        @app.get(_C + '/stock/journal')
        def journal_stock(cid: str):
            return stock.journal(cid)

        @app.post(_C + '/stock/voice')
        def voice_stock(cid: str, body: dict, request: Request):
            data, headers = stock.voice(cid, **_studio_body(request, body, ('request_id',)))
            return Response(data, media_type='audio/wav', headers=headers)

    if training is not None:
        route = _C + '/training'

        @app.get(route)
        def sessions(cid: str):
            return training.sessions(cid)

        @app.post(route)
        def start_session(cid: str, body: dict):
            return training.start(cid, **_body(body, ('config_version', 'consent')))

        @app.get(route + '/{sid}')
        def session(cid: str, sid: str):
            return training.detail(cid, sid)

        @app.post(route + '/{sid}/turn')
        def training_turn(cid: str, sid: str, body: dict):
            return training.turn(cid, sid, **_body(body, ('text', 'request_id')))

        @app.post(route + '/{sid}/sources')
        def cite(cid: str, sid: str, body: dict):
            keys = ('utterance_id', 'field', 'item_id', 'start_char', 'end_char')
            return training.cite(cid, sid, **_body(body, keys, ('replaces',)))

        @app.get(route + '/{sid}/sources/{source_id}')
        def training_source(cid: str, sid: str, source_id: str):
            return training.source(cid, sid, source_id)

        @app.get(route + '/{sid}/audio/{track_id}')
        def training_audio(cid: str, sid: str, track_id: str, request: Request):
            code, headers, body = training.audio(cid, sid, track_id, request.headers.get('range'))
            return Response(body, status_code=code, media_type='audio/wav', headers=headers)

    from .dual_profile import install_profile
    app.state.dual = dual
    install_profile(app, service, studio, dual)
    from .dual_web import install_dual
    install_dual(app, service, dual, executor=executor)
    from .speed_settings import install_speed
    app.state.speed_capabilities = {
        'studio': studio.speed_capabilities, 'browser': studio.speed_capabilities,
        'engine': getattr(executor, 'speed_capabilities', {})}
    install_speed(app, service, studio, dual)
    return app
