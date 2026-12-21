"""Composition of the published campaign API, Wiki voice runtime and durable test results."""
from __future__ import annotations

import asyncio
import base64
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, closing
from datetime import datetime, timezone
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import struct
import tomllib
from time import perf_counter, time
from uuid import uuid4
import wave

import httpx
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import TypeAdapter
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection

from agrobot.api_campaigns import Conflict
from agrobot.funnel import initial_stage
from agrobot.publication import current_view, kb_pair
from agrobot.storage import connect
from agrobot.web import create_app as management_app
from app.config import ROOT
from app.contracts import ContinuousInputEvent, ErrorEvent, ModuleError, PCMInputChunk, PCMOutputChunk, ReadyEvent, SpeechRequest
from app.session import Services
from integration.actions import CampaignActions
from integration.contracts import CallScope, CampaignSnapshot
from integration.model_dialogue import ModelDialogueController
from integration.extraction import DeepSeekExtractor
from integration.postcall import CompletionCoordinator
from integration.browser_reports import BrowserReports
from integration.voice import business_conversation

logger = logging.getLogger(__name__)
CONTROL = TypeAdapter(ContinuousInputEvent)
MAX_RECORD_BYTES = 60 * 60 * 24000 * 2


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def jsonable(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def csv_env(name, default=""):
    return tuple(part.strip() for part in os.getenv(name, default).split(",") if part.strip())


class IntegrationRuntime:
    def __init__(self, path, services, settings, detector_factory):
        if settings.llm_model.casefold() != "gigachat4":
            raise ValueError("Integrated real-time model must be GigaChat4")
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.test_path = Path(os.getenv("CALL_BOT_TEST_DB", str(self.path.with_name("browser-tests.sqlite")))).resolve()
        if self.path == self.test_path:
            raise ValueError("test and live databases must be separate")
        self.test_path.parent.mkdir(parents=True, exist_ok=True)
        self.recordings = self.test_path.parent / "test-audio"
        self.recordings.mkdir(mode=0o700, exist_ok=True)
        self.services = services
        self.settings = settings
        self.detector_factory = detector_factory
        self.owner = os.getenv("CALL_BOT_OWNER", "local")
        self.mode = os.getenv("CALL_BOT_MODE", "observation")
        if self.mode not in ("observation", "live"):
            raise ValueError("unsupported CALL_BOT_MODE")
        self.allowed_hosts = csv_env("CALL_BOT_ADMIN_HOSTS")
        self.public_demo = os.getenv("CALL_BOT_PUBLIC_DEMO", "false").casefold() == "true"
        self.admin_password = os.getenv("CALL_BOT_ADMIN_PASSWORD", "")
        self.admin_user = os.getenv("CALL_BOT_ADMIN_USER", "admin")
        if self.allowed_hosts and not self.admin_password and not self.public_demo:
            raise ValueError("external management hosts require authentication")
        self.cookie = secrets.token_urlsafe(32)
        self.skills = csv_env("CALL_BOT_SKILLS", "prices,availability,catalogue,external")
        self.dids = csv_env("CALL_BOT_DIDS", "+12025550101,+12025550102")
        self.line_id = os.getenv("CALL_BOT_LINE_ID", "local-1")
        self.allowed_action_hosts = csv_env("CALL_BOT_ACTION_HOSTS")
        self.mock_responses = json.loads(os.getenv("CALL_BOT_MOCK_RESPONSES", "{}"))
        self.extractor = DeepSeekExtractor.from_env()
        self.test_completion = CompletionCoordinator(self.test_path, extractor=self.extractor, mode="browser_test")
        self.live = None
        self.management = None
        self.reports = None
        self.stop_worker = asyncio.Event()
        with closing(connect(self.path)):
            pass
        if self.mode == "live":
            from integration.telephony import LiveRuntime
            from integration.postcall import LivePostCallWorker
            config = dict(base_url=os.getenv("CALL_BOT_ARI_URL", "http://127.0.0.1:8088/ari"),
                          profile_id=self.line_id, source="ui", app=os.getenv("CALL_BOT_ARI_APP", "call-bot"),
                          trunk=os.environ["CALL_BOT_ARI_TRUNK"], username=os.environ["CALL_BOT_ARI_USER"],
                          password=os.environ["CALL_BOT_ARI_PASSWORD"], dids=list(self.dids),
                          connect_timeout=3, event_timeout=5, stop_timeout=5)
            self.live_postcall = LivePostCallWorker(self.extractor)
            self.live = LiveRuntime(self.path, self.owner, ari_config=config, skills=self.skills,
                                    allowed_targets=csv_env("CALL_BOT_ALLOWED_TARGETS"),
                                    capacity=int(os.getenv("CALL_BOT_LINE_CAPACITY", "1")),
                                    finish_one=self.live_postcall.finish_one)
        self.management = management_app(self.path, owner_id=self.owner, dids=self.dids, lines=[self.line_id],
                                         skills=self.skills, integration=self,
                                         executor=None if self.live is None else self.live.executor)
        self.reports = self.management.state.reports
        self.reports.browser_reports = BrowserReports(self.test_completion, self.recordings)
        if os.getenv("CALL_BOT_SEED_AGRO", "false").lower() == "true":
            self.seed_agro()

    def voices(self):
        if self.settings.tts_provider == "speechkit":
            with self.settings.speechkit_voices_path.open("rb") as file:
                voices = list(tomllib.load(file)["voices"])
            preferred = self.settings.speechkit_tts_voice
            return [preferred, *[v for v in voices if v != preferred]]
        return [self.settings.tts_voice]

    def capabilities(self):
        return dict(llm=True, asr=True, tts=True, voices=self.voices(), dial=self.live is not None,
                    operations=bool(self.live and self.allowed_action_hosts), campaign_test=True,
                    post_call_configured=self.extractor.configured, mode=self.mode)

    async def diagnostics(self):
        """Authenticated on-demand health probe and local durable queue counters."""
        async def http_health(client, endpoint):
            at = perf_counter()
            try:
                url = endpoint.rstrip("/").removesuffix("/v1") + "/health"
                response = await client.get(url)
                state = "ready" if response.is_success else "unavailable"
                return dict(state=state, status=response.status_code,
                            latency_ms=round((perf_counter() - at) * 1000, 1))
            except httpx.HTTPError:
                return dict(state="unavailable", error="provider_transport")

        async def tts_health():
            at = perf_counter()
            try:
                async with asyncio.timeout(3), aclosing(self.services.tts.stream(SpeechRequest(text="Проверка."))) as stream:
                    async for chunk in stream:
                        if chunk.data:
                            return dict(state="ready", latency_ms=round((perf_counter() - at) * 1000, 1))
                return dict(state="unavailable", error="empty_audio")
            except (TimeoutError, ModuleError, httpx.HTTPError):
                return dict(state="unavailable", error="provider_transport")

        async def stt_health(client):
            if self.settings.stt_provider == "qwen":
                return await http_health(client, self.settings.stt_api_url or self.settings.audio_api_url)
            at = perf_counter()
            try:
                async with asyncio.timeout(5):
                    stream = await self.services.stt.open_stream()
                    try:
                        await stream.feed(PCMInputChunk(bytes(3200)))
                        await stream.finish()
                    finally:
                        await stream.close()
                return dict(state="ready", latency_ms=round((perf_counter() - at) * 1000, 1))
            except (TimeoutError, ModuleError):
                return dict(state="unavailable", error="provider_transport")

        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            llm, asr, tts = await asyncio.gather(http_health(client, self.settings.llm_api_url),
                stt_health(client), tts_health())

        def counts(db, statement, params):
            return {str(row[0]): row[1] for row in db.execute(statement, params)}

        with closing(self.test_completion._connect()) as db:
            tested = counts(db, "SELECT state,count(*) FROM callbot_finish WHERE owner_id=? GROUP BY state", (self.owner,))
            stalled_test = db.execute("SELECT count(*) FROM callbot_finish WHERE owner_id=? AND state='processing' AND lease_until<=?",
                                      (self.owner, time())).fetchone()[0]
            test_errors = counts(db, "SELECT last_error,count(*) FROM callbot_finish WHERE owner_id=? AND last_error IS NOT NULL GROUP BY last_error", (self.owner,))
        with closing(connect(self.path)) as db:
            runs = counts(db, "SELECT state,count(*) FROM attempt_runs WHERE owner_id=? GROUP BY state", (self.owner,))
            jobs = counts(db, "SELECT j.state,count(*) FROM attempt_jobs j JOIN attempt_runs r ON r.id=j.run WHERE r.owner_id=? GROUP BY j.state", (self.owner,))
            live_jobs = counts(db, "SELECT p.background,count(*) FROM reservation_progress p JOIN attempt_runs r ON r.id=p.run WHERE r.owner_id=? GROUP BY p.background", (self.owner,))
            columns = {row[1] for row in db.execute("PRAGMA table_info(reservation_progress)")}
            live_errors, stalled_live = {}, 0
            if "callbot_error" in columns:
                live_errors = counts(db, "SELECT p.callbot_error,count(*) FROM reservation_progress p JOIN attempt_runs r ON r.id=p.run WHERE r.owner_id=? AND p.callbot_error IS NOT NULL GROUP BY p.callbot_error", (self.owner,))
                stalled_live = db.execute("SELECT count(*) FROM reservation_progress p JOIN attempt_runs r ON r.id=p.run WHERE r.owner_id=? AND p.background='running' AND p.callbot_lease_until<=?", (self.owner, time())).fetchone()[0]
            unknown = 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='integrated_tool_receipts'").fetchone():
                unknown = db.execute("SELECT count(*) FROM integrated_tool_receipts WHERE owner_id=? AND (receipt IS NULL OR json_extract(receipt,'$.outcome')='unknown')", (self.owner,)).fetchone()[0]
        return dict(mode=self.mode, voice=dict(llm=dict(model=self.settings.llm_model, **llm),
            asr=dict(provider=self.settings.stt_provider, model=self.settings.active_stt_model, **asr),
            tts=dict(provider=self.settings.tts_provider, **tts)),
            queue=dict(runs=runs, jobs=jobs, dialer=self.live is not None),
            post_call=dict(configured=self.extractor.configured, model="deepseek-flash", live=live_jobs,
                           browser_test=tested, stalled_live=stalled_live, stalled_test=stalled_test,
                           live_errors=live_errors, browser_errors=test_errors),
            actions=dict(unknown=unknown))

    def services_for_voice(self, voice):
        if voice not in self.voices():
            raise ValueError("profile.voice: голос больше не поддерживается")
        tts = self.services.tts
        if self.settings.tts_provider == "speechkit" and voice != self.settings.speechkit_tts_voice:
            from app.speechkit_tts import SpeechKitSynthesizer
            with self.settings.speechkit_voices_path.open("rb") as file:
                roles = tomllib.load(file)["voices"][voice]
            role = self.settings.speechkit_tts_role if self.settings.speechkit_tts_role in roles else ""
            adjusted = self.settings.model_copy(update={"speechkit_tts_voice": voice, "speechkit_tts_role": role})
            tts = SpeechKitSynthesizer(adjusted, tts.stub)
            tts.slots = self.services.tts.slots
        return Services(self.services.stt, tts, self.services.dialogue)

    async def preview_voice(self, reports, manager_id, body):
        manager = reports.manager(manager_id)
        if manager["version"] != body["version"]:
            raise Conflict("version: профиль изменился")
        text = body.get("text") or "Здравствуйте! Я голосовой менеджер."
        if not isinstance(text, str) or not text.strip() or len(text) > 300:
            raise ValueError("text: укажите текст до 300 символов")
        provider = self.services_for_voice(manager["profile"]["voice"]).tts
        try:
            return (await provider.synthesize(SpeechRequest(text=text))).data
        except ModuleError as error:
            raise HTTPException(503, "Голосовой провайдер недоступен") from error

    def seed_agro(self):
        if self.reports.tree()["managers"]:
            return
        manager = self.reports.create_manager("Менеджер по закупкам", "agro", command_id="d7d69abfe95348f5b2da6885c0f04903")
        campaign = self.reports.create_campaign(manager["id"], "Агро-закупки", "agro", command_id="b402e14430d44fe5a9a44ada87eb8d55")
        preview = self.reports.preview(campaign["id"], campaign["version"], manager["version"])
        if preview.get("blocked") or not preview.get("token"):
            raise RuntimeError("initial Agro publication blocked")
        self.reports.publish(campaign["id"], preview["token"], "8dd906a6735a40908c827b4d2e7df3ef")

    def snapshot(self, cid):
        with self.reports.db() as db:
            view = current_view(db, self.owner, cid)
            versions = kb_pair(db, self.owner, view["manager_id"], cid)
            return CampaignSnapshot(owner_id=self.owner, manager_id=view["manager_id"], campaign_id=cid,
                snapshot_id=uuid4().hex, config_version=view["config_version"], manager_version=view["manager_version"],
                kb_versions=versions, blocks=view["blocks"], profile=view["profile"], delivery=view["delivery"],
                rights={"mode": "browser_test", "dids": [], "skills": view["profile"]["skills"]})

    def action_port(self, scope, snapshot):
        test = scope.mode == "browser_test"
        return CampaignActions(self.path, self.test_path if test else self.path, snapshot, scope,
                               mock_responses=self.mock_responses if test else None, allowed_hosts=self.allowed_action_hosts)

    def test_result(self, cid, aid):
        status = self.test_completion.job_status(aid, owner_id=self.owner, campaign_id=cid)
        if status is None:
            return {"status": "waiting", "result": None}
        result = self.test_completion.result(aid, owner_id=self.owner, campaign_id=cid)
        materials = self.test_completion.materials(aid, owner_id=self.owner, campaign_id=cid) if result is not None else None
        return {"job": jsonable(status), "result": jsonable(result), "materials": jsonable(materials)}

    def test_audio(self, cid, aid, track):
        data = self.test_completion.materials(aid, owner_id=self.owner, campaign_id=cid)
        if data is None or track not in (f"{aid}-in.wav", f"{aid}-out.wav"):
            raise PermissionError("unknown test recording")
        if track not in data["packet"]["materials"]["audio_refs"]:
            raise PermissionError("unknown test recording")
        path = self.recordings / track
        if not path.is_file():
            raise PermissionError("missing test recording")
        return path

    def authenticated(self, scope):
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        local_host = host.split(":")[0] in ("localhost", "127.0.0.1")
        if not local_host and host not in self.allowed_hosts:
            return False
        connection = HTTPConnection(scope)
        if self.public_demo or not self.admin_password:
            return bool(connection.client and connection.client.host in ("127.0.0.1", "::1"))
        if hmac.compare_digest(connection.cookies.get("call_bot_admin", ""), self.cookie):
            return True
        value = headers.get("authorization", "")
        try:
            scheme, credentials = value.split(" ", 1)
            decoded = base64.b64decode(credentials, validate=True).decode("utf-8")
            return scheme.casefold() == "basic" and hmac.compare_digest(decoded, self.admin_user + ":" + self.admin_password)
        except (ValueError, UnicodeError):
            return False

    def audio_file(self, aid, direction, rate, source):
        if not source:
            return None
        path = self.recordings / f"{aid}-{direction}.wav"
        with wave.open(str(path), "wb") as writer:
            writer.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            writer.writeframes(source)
        return path.name

    @asynccontextmanager
    async def lifespan(self):
        async with AsyncExitStack() as stack:
            webhook = None
            if self.live is not None:
                from integration.webhook import PostCallWebhook
                webhook = PostCallWebhook.from_env(self.path, self.owner, allowed_hosts=self.allowed_action_hosts)
                await self.live.start(self.services, self.settings, self.detector_factory, effects_factory=self.action_port, services_factory=self.services_for_voice)
                stack.push_async_callback(self.live.close)
            await stack.enter_async_context(self.management.router.lifespan_context(self.management))
            workers = [asyncio.create_task(self.test_completion.run_worker(self.stop_worker))]
            if self.live is not None:
                from integration.actions import run_action_recovery
                workers.append(asyncio.create_task(run_action_recovery(
                    self.path, self.path, self.owner, self.allowed_action_hosts, self.stop_worker)))
                if webhook is not None:
                    workers.append(asyncio.create_task(webhook.run(self.stop_worker)))
            try:
                yield self
            finally:
                self.stop_worker.set()
                try:
                    await asyncio.wait_for(asyncio.gather(*workers), 30)
                except TimeoutError:
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)


class ManagementDispatch:
    """Keep the old Wiki root/WS routing while mounting the management API at the same origin."""
    def __init__(self, app, runtime):
        self.app, self.runtime = app, runtime

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        managed = path in ("/manager", "/manager/") or path.startswith(("/api/", "/static/"))
        protected = managed or path == "/campaign-test" or path.startswith("/ws/campaign/")
        if not protected or scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        runtime = self.runtime()
        if runtime is None or not runtime.authenticated(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = PlainTextResponse("Authentication required", status_code=401,
                                         headers={"WWW-Authenticate": 'Basic realm="Call Bot"', "Cache-Control": "no-store"})
            return await response(scope, receive, send)
        if scope["type"] == "websocket":
            return await self.app(scope, receive, send)
        if path in ("/manager", "/manager/"):
            scope = dict(scope, path="/", raw_path=b"/")
        host = Headers(scope=scope).get("host", "")
        cookie = (f"call_bot_admin={runtime.cookie}; Path=/; HttpOnly; SameSite=Strict" +
                  ("; Secure" if host in runtime.allowed_hosts else "")).encode("ascii")

        async def send_with_cookie(event):
            if event["type"] == "http.response.start" and runtime.admin_password and not runtime.public_demo:
                event = dict(event, headers=[*event["headers"], (b"set-cookie", cookie)])
            await send(event)
        target = runtime.management if managed else self.app
        await target(scope, receive, send_with_cookie)


def install_routes(app):
    @app.get("/campaign-test")
    async def campaign_test():
        return FileResponse(ROOT / "web" / "index.html")

    @app.websocket("/ws/campaign/{cid}")
    async def campaign_socket(socket: WebSocket, cid: str):
        runtime = app.state.integration
        host, origin = socket.headers.get("host", ""), socket.headers.get("origin")
        if (not runtime.settings.stream_audio or not runtime.settings.server_vad or
                origin not in (None, "http://" + host, "https://" + host)):
            await socket.close(code=1008)
            return
        try:
            snapshot = runtime.snapshot(cid)
            services = runtime.services_for_voice(snapshot.profile["voice"])
        except (KeyError, ValueError, PermissionError):
            await socket.close(code=1008)
            return
        scope = CallScope(owner_id=runtime.owner, manager_id=snapshot.manager_id, campaign_id=cid,
                          snapshot_id=snapshot.snapshot_id, attempt_id=uuid4().hex, mode="browser_test",
                          session_id=uuid4().hex, config_version=snapshot.config_version, manager_version=snapshot.manager_version)
        controller = ModelDialogueController(snapshot, scope, semantic_model=services.dialogue.llm,
                                        effects=runtime.action_port(scope, snapshot))
        await socket.accept()
        started = utc_now()
        receive_pcm, sent_pcm = bytearray(), bytearray()
        wire_lock = asyncio.Lock()

        async def emit(turn_id, event):
            async with wire_lock:
                if isinstance(event, PCMOutputChunk):
                    if len(sent_pcm) + len(event.data) <= MAX_RECORD_BYTES:
                        sent_pcm.extend(event.data)
                    await socket.send_bytes(struct.pack("!I", turn_id) + event.data)
                else:
                    await socket.send_json({**event.model_dump(mode="json"), "turn_id": turn_id})

        conversation = business_conversation(services, runtime.settings, runtime.detector_factory, controller, emit)
        reason = "browser_closed"
        try:
            await socket.send_json({"type": "test_started", "attempt_id": scope.attempt_id, "campaign_id": cid, "turn_id": 0})
            await emit(0, ReadyEvent())
            await conversation.start()
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                try:
                    data = message.get("bytes")
                    if data is not None:
                        chunk = PCMInputChunk(data)
                        if len(receive_pcm) + len(chunk.data) <= MAX_RECORD_BYTES:
                            receive_pcm.extend(chunk.data)
                        await conversation.feed(chunk)
                    else:
                        await conversation.control(CONTROL.validate_json(message.get("text") or ""))
                except ValueError:
                    await emit(0, ErrorEvent(message="Некорректное голосовое сообщение."))
        except (WebSocketDisconnect, RuntimeError):
            pass
        except ModuleError:
            reason = "voice_provider_failed"
        finally:
            # Media closure is independent of the second LLM and the finish is durable.
            await conversation.close()
            capture = await conversation.capture()
            refs = tuple(ref for ref in (runtime.audio_file(scope.attempt_id, "in", 16000, receive_pcm),
                                         runtime.audio_file(scope.attempt_id, "out", 24000, sent_pcm)) if ref)
            try:
                runtime.test_completion.accept_finish(snapshot, scope, capture, technical_status="answered",
                    end_reason=reason, started_at=started, answered_at=started, ended_at=utc_now(),
                    base_card={}, prior_stage=initial_stage(snapshot.blocks["funnel"]),
                    retry_allowed=False, audio_refs=refs,
                    audio_status="partial" if refs else "missing", missing_reasons=("browser test audio delivery is segment-scoped",))
            except Exception:
                logger.exception("Could not seal browser-test capture for attempt %s", scope.attempt_id)
