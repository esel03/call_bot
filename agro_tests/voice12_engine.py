"""Изолированное измерение движка на 16 кГц PCM с реальным программным приёмником.

Организационный контекст принадлежит только этому стенду. Здесь нет адресов АТС,
транков и подключения к оператору. Наблюдается штатный потребитель основной линии.
"""
import asyncio
import audioop
from concurrent.futures import Future
from contextlib import contextmanager, ExitStack
from dataclasses import asdict
from hashlib import sha256
import json
import re
from threading import Event, Thread
from time import monotonic_ns
from uuid import uuid4
import wave

from agrobot.audio_frames import SLIN16, FRAME_BYTES
from agrobot.audio_pipeline import AudioPipeline, InferencePool
from agrobot.dual_line import LineQuestions, bind_questions
from agrobot import autonomous, dialog_plan
from agrobot.question_session import QuestionSession
from agrobot.question_state import Question, Context, Event as QuestionEvent
from agrobot.line_speed import bind_speed
from agrobot.line_session_policy import LineIdentity
from agrobot.line_session_voice import LineFlow, _receive
from agrobot.local_dialogue import LocalTTS, DialogueSession
from agrobot.media import MediaSession
from voice12_models import Models, resource_guard
from agrobot.speech import GigaAMAdapter, SpeechSession, LocalVAD
from agrobot.voice_experiment_models import WhisperPrefixes
from voice12_receiver import receiver


def ms():
    return monotonic_ns()//1_000_000


async def wait_ms(n):
    await asyncio.sleep(n/1000)


@contextmanager
def _receiver():
    # Каждый проигрыватель живёт в собственном браузере и потоке, иногда их три.
    ready, stop = Future(), Event()

    def run():
        try:
            with receiver() as sink:
                ready.set_result(sink)
                stop.wait()
        except BaseException as error:
            if not ready.done():
                ready.set_exception(error)
            else:
                raise
    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        yield ready.result(timeout=30)
    finally:
        stop.set()
        thread.join(10)


class Payload:
    """Измеритель одной двунаправленной сессии. Пакеты по 20 мс без ожидания Whisper."""
    def __init__(self, sink, case):
        self.sink, self.case, self.trace = sink, case, case.trace
        self.frames, self.done = asyncio.Queue(), asyncio.Event()
        self.closed = False
        self.response = None
        self.proofs = {}
        self.first = self.flush = None
        self.speed = None
        self.pair = self.token = None
        self.held = {}
        self.previous = self.previous_first = None
        self.previous_done = False
        self.resample = None

    async def reset(self):
        self.sink.reset()
        async with asyncio.timeout(2):
            while self.sink.empty_receipt(self.sink.epoch) is None:
                await asyncio.sleep(.003)
        self.case.receiver = True

    async def input(self, path=None, row=None):
        path,row=path or self.case.wav,row or self.case.row
        raw = path.read_bytes()
        if sha256(raw).hexdigest()!=row['sha256']:
            raise ValueError('Изменился WAV')
        with wave.open(str(path)) as stream:
            if stream.getparams()[:3] != (1,2,16000):
                raise ValueError('Ожидается PCM16 mono 16 kHz')
            pcm = stream.readframes(stream.getnframes())
        if len(pcm)%FRAME_BYTES:
            raise ValueError('Неполный входной кадр')
        start = monotonic_ns()
        end = row['physical_end']*2
        onset = row['speech_samples'][0][0]*2
        for offset in range(0,len(pcm),FRAME_BYTES):
            due = start + (1+offset//FRAME_BYTES)*20_000_000
            await asyncio.sleep(max(0,(due-monotonic_ns())/1e9))
            if self.closed:
                return
            now = monotonic_ns()
            if offset == 0:
                self.trace.mark('rx_start',now-20_000_000)
            if self.previous and not self.previous_done and offset <= onset < offset+FRAME_BYTES:
                resume=now-(offset+FRAME_BYTES-onset)*31250
                self.trace.mark('resumed',resume,response_id=self.previous[0])
                self.trace.mark('barge_in',resume,response_id=self.previous[0])
            if offset < end <= offset+FRAME_BYTES:
                self.trace.mark('physical_end',now-(offset+FRAME_BYTES-end)*31250)
                self.trace.mark('rx_last_voice',now)
            self.frames.put_nowait(pcm[offset:offset+FRAME_BYTES])

    async def prelude(self,consumer,deadline):
        """Сверка в той же сессии, по настоящей реплике, с квитанцией именно этого плеера."""
        from voice12_prelude import prelude
        path, row = prelude(self.case.wav.parent)
        complete = self.case.row['prior']=='price_check_heard'
        if self.flow.individual is None:
            raise ValueError('У этой линии нет индивидуальной сверки')
        async with asyncio.timeout(deadline):
            await self.input(path,row)
            while not consumer.done():
                proof = self.pair
                events = self.flow.individual.dialogue.deliveries
                found = next((e for e in events if proof and e['response_id']==proof[0]
                              and e['kind']=='playback_started' and e['generation']==proof[1]), None)
                if found and self.first and self.sink.audible(after=self.first):
                    if not any(f['field']=='offers.price' and f['item_id']=='P1' and f['value']==15000
                               for f in found['fields']):
                        break
                    done = any(e['kind']=='playback_done' and e['response_id']==proof[0]
                               and e['generation']==proof[1] for e in events)
                    if complete and not done:
                        await asyncio.sleep(.005)
                        continue
                    if not complete and (done or self.done.is_set()):
                        break
                    self.previous = proof
                    self.previous_done = done
                    self.previous_first = self.first
                    self.first = None
                    self.done.clear()
                    self.trace.begin_control()
                    return
                await asyncio.sleep(.005)
        raise ValueError('Нет подтверждённой сверки по первой партии')

    def check_prior(self):
        if not self.previous or self.previous_done:
            return
        delivery = self.flow.individual.dialogue.deliveries
        relevant = [e['kind'] for e in delivery if e['response_id']==self.previous[0]
                    and e['generation']==self.previous[1]]
        if 'playback_aborted' not in relevant or 'playback_done' in relevant:
            self.trace.mark('miss',reason='previous_answer_not_cut')
            self.case.quality = False
        previous = [tick for tick in self.sink.audible(self.previous_first)
                    if self.first is None or tick<self.first]
        if previous:
            self.trace.mark('last_heard',previous[-1],response_id=self.previous[0])

    async def recv(self):
        return await self.frames.get()

    async def send_bytes(self, frame):
        if self.closed or not self.response:
            raise ValueError('Нет допуска к передаче')
        key = self.response['response_id'], self.response['playback_epoch']
        narrow,self.resample = audioop.ratecv(frame,2,1,16000,8000,self.resample,1,1)
        if self.pair != key:
            self.pair = key
            self.sink.marker(key[0],'start',key[1])
        if self.first is None and key!=self.previous and audioop.rms(narrow,2)>=32:
            self.first = monotonic_ns()
            if not self.speed or not self.speed.enabled:
                self.trace.mark('first_sent',self.first,**self.hold(self.response))
        self.sink.push(narrow)

    def hold(self, marker):
        key = marker['response_id']
        resolved = self.trace.delivery(key, marker['playback_epoch'])
        if resolved:
            return resolved
        return dict(turn=marker['turn_id'], candidate=key, generation=marker['playback_epoch'],
                    source='regular',response_id=key)

    def end(self,work):
        if self.pair == work.key:
            self.sink.marker(work.key[0],'end',work.key[1])
            # Как в живом канале, после последнего голосового кадра линия
            # продолжает передавать тишину. Это освобождает одиночный кадр,
            # оставшийся в буфере с порогом старта 40 мс. Квитанцию отдаёт
            # лишь сам плеер, уже по завершении всей размеченной фразы.
            for _ in range(2):
                self.sink.push(bytes(320))

    async def player(self, key):
        self.response = key.copy()
        pair = key['response_id'],key['playback_epoch']
        kind = 'end' if pair in self.proofs else 'start'
        while not self.closed:
            proof = next((stamp for stamp,event in reversed(self.sink.events)
                          if event.get('epoch')==self.sink.epoch
                          and event.get('marker')==dict(kind=kind,id=pair[0],generation=pair[1])), None)
            if proof is not None:
                self.proofs[pair] = proof
                if kind=='end':
                    if not self.speed or not self.speed.enabled:
                        self.trace.mark('playback_done',proof,**self.hold(key))
                    self.done.set()
                return dict(key,event_id=uuid4().hex,kind='playback_done' if kind=='end' else 'playback_started',
                            at_ms=proof//1_000_000)
            await asyncio.sleep(.004)
        raise EOFError

    async def send_text(self,text):
        if text!='FLUSH_MEDIA':
            raise ValueError('Неизвестная команда')
        self.sink.reset()
        self.flush = self.sink.epoch
        if self.response and (not self.speed or not self.speed.enabled):
            self.trace.mark('playback_aborted',**self.hold(self.response))
        self.trace.mark('flush')
        self.resample = None

    async def empty(self, key):
        if self.flush is None:
            raise ValueError('Нет запроса очистки')
        while (stamp:=self.sink.empty_receipt(self.flush)) is None:
            await asyncio.sleep(.004)
        return dict(key,event_id=uuid4().hex,kind='player_empty',at_ms=stamp//1_000_000)

    async def wait_empty(self,response_id,epoch):
        return await self.flow.flushed(self.who,response_id,epoch,ms)

    async def close(self):
        self.closed = True

    def observe(self):
        if not self.first:
            return
        actual = self.sink.audible(self.first)
        if actual and self.response:
            marker = self.hold(self.response)
            self.trace.mark('heard',actual[0],**marker)
            self.trace.mark('last_heard',actual[-1],**marker)


class Input(SpeechSession):
    def _emit(self, out, kind, now, **fields):
        super()._emit(out,kind,now,**fields)
        if kind in ('partial','final'):
            text = out[-1].get('text','')
            norm = ' '.join(re.findall(r'\w+',text.casefold()))
            # Регистрируем только отношение двух гипотез, не их тексты.
            prev = getattr(self,'previous',None)
            self.revisions.append(dict(kind=kind,rev=out[-1]['revision'],
                  length=len(text),comparison='first' if prev is None else 'same' if text==prev[0]
                  else 'format' if norm==prev[1] else 'words'))
            self.previous=(text,norm)
            if kind=='final':
                self.previous=None
        if kind in ('partial','final') and (not self.speed or not self.speed.speed.enabled):
            self.probe.mark(kind,turn=out[-1]['turn_id'],revision=out[-1].get('revision'))
        if kind=='review':
            self.probe.mark('miss',reason=fields.get('reason') or 'review')
            if fields.get('reason')=='input_loss':
                self.probe.mark('word_loss')

class Output(DialogueSession):
    def _record(self,work,kind,**details):
        super()._record(work,kind,**details)
        if kind=='sent':
            self.wire.end(work)
        elif kind=='authorized':
            if not self.wire.speed or not self.wire.speed.enabled:
                self.wire.trace.mark(kind, **self.wire.hold(work.address))
            self.wire.held[work.key] = work.permit['text']
        elif kind in ('interrupted','cancelled','superseded'):
            self.wire.trace.mark('cancel',reason=kind,**self.wire.hold(work.address))

    async def _run(self,work,name,fn,*args):
        if name not in ('llm','tts'):
            return await super()._run(work,name,fn,*args)
        tag = self.wire.hold(work.address)
        self.wire.trace.mark('queue_start',**tag)

        def observed(*arguments):
            self.wire.trace.mark('queue_end',**tag)
            if name=='llm':
                self.wire.trace.mark('qwen_start',**tag)
            try:
                return fn(*arguments)
            except Exception as error:
                safe = str(error) if str(error) in (
                    'free_response_denied','free_response_unavailable','unapproved_free_response',
                    'invalid_free_response','unapproved question','context overflow') else type(error).__name__
                self.wire.trace.mark('miss',reason=safe.replace(' ','_'),**tag)
                raise
            finally:
                if name=='llm':
                    self.wire.trace.mark('qwen_end',**tag)
        return await super()._run(work,name,observed,*args)


class Voice:
    """Piper из проекта вычисляет всю реплику до первой итерации синтезатора."""
    def __init__(self,backend,wire):
        self.backend,self.wire=backend,wire

    def capabilities(self):
        return self.backend.capabilities()

    def synthesize(self,text,stop):
        tag = self.wire.hold(self.wire.response) if self.wire.response else {}
        self.wire.trace.mark('piper_start',**tag)
        ready = False
        for pcm in self.backend.synthesize(text,stop):
            if not ready:
                ready = True
                self.wire.trace.mark('piper_end',**tag)
            yield pcm


class Recognizer(WhisperPrefixes):
    """Реальные растущие префиксы, одни веса, независимые PCM и ревизии для каждой линии."""
    def __init__(self,model,trace):
        self._model, self._step, self._limit, self._finite = model,20,1500,False
        self._reset()
        self.probe = trace


class Session:
    """Разрешает только собственный программный приёмник. Никаких внешних набора и сброса."""
    def __init__(self,case,wire,policy):
        session = case.trace.series['session']
        self.identity = LineIdentity(case.service.owner,case.cid,uuid4().hex,'training',
                case.trace.series['attempt'],'test-'+session,'pcm-'+session,session,
                'rx-'+session,'media-'+session,uuid4().hex,digest_of(case.context),case.mid,
                case.plan['manager_version'],case.version,1,case.plan['revision'],uuid4().hex,1,1)
        self.wire,self.policy,self.line = wire,policy,self
        self.stopped = Event()

    def live(self):
        if (self.wire.closed or self.stopped.is_set() or self.wire.sink.closed.is_set()
                or self.wire.case.trace.series['session']!=self.identity.session_id):
            raise PermissionError('Проигрыватель закрыт')

    def hangup(self,line_id):
        if line_id!=self.identity.line_id:
            raise PermissionError('Не эта линия')
        self.stopped.set()
        self.wire.sink.reset()
        return dict(line_id=line_id,result='requested')


def digest_of(value):
    return sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def open_flow(access, case):
    wire = access.wire
    who = wire.who = access.identity
    addr = dict(attempt_id=who.attempt_id,session_id=who.session_id,line_id=who.line_id)
    questions = QuestionSession(owner_id=who.owner_id,campaign_id=who.campaign_id,
                                contact_id=who.contact_id,**addr)
    ident = asdict(who)
    state = dict(ident,card_version=case.plan['card_version'],active=True,can_speak=True,
                 prompt=case.plan['goal'],schema=case.plan['schema'],card=case.plan['card'],
                 question=None,clarifications=[],references=[],resolved=[])

    def update(event):
        access.live()
        state.update(turn_id=event['turn_id'], revision=event['revision'],
                     playback_epoch=event['playback_epoch'], final_text=event['text'])

    if case.variant == 'А':
        # Старая локальная публикация выбирает первый вопрос без внешнего или
        # индивидуального плана. Не приписываем ей функцию свободной генерации.
        scope = dict(owner_id=who.owner_id,campaign_id=who.campaign_id,run_id=who.run_id)
        policy = autonomous._policy(scope,case.view)
        gate = dialog_plan._gate('LOCAL_ONLY',policy,case.view)
        base = dialog_plan._prepare(gate,policy,None,scope,case.view,1)
        if base['source']!='local_template':
            raise ValueError('Не получен прежний локальный план')
        def legacy(event):
            update(event)
            if questions.state.open_ids() or not base['plan']['questions']:
                return
            item = base['plan']['questions'][0]
            table,_,field = item['path'].rpartition('.')
            if table:
                raise ValueError('Прежнему плану нужна конкретная строка')
            q = Question(uuid4().hex,None,None,field,'local_template',event['turn_id'],'base')
            questions.apply(QuestionEvent('enqueue',q),Context(True,False,False,set(),(),False),**addr)
            state['question'] = dict(field=field,question_id=q.question_id,text=item['text'],
                                     table_key=None,item_id=None,source=q.source)
        flow = LineFlow(questions,state.copy,legacy,wire.player,wire.empty)
    else:
        mapped = LineQuestions(who,case.plan,case.service.dual,script=case.view['blocks']['dialogue'])
        flow = bind_questions(LineFlow(questions,state.copy,update,wire.player,wire.empty),mapped)
    wire.flow = flow
    flow.validate(who)
    return flow


async def one(case,runner,sink,pool):
    probe = case.trace
    wire = Payload(sink,case)
    await wire.reset()
    access = Session(case,wire,runner.policy)
    flow = open_flow(access,case)
    who = access.identity
    addr = dict(attempt_id=who.attempt_id,session_id=who.session_id,line_id=who.line_id)
    media = MediaSession(who.session_id,wire,SLIN16,supports_flush=True,passthrough=False)
    pipe = AudioPipeline(media,pool,clock_ms=ms,sleep_ms=wait_ms)
    speech = Input(pipe,pool,LocalVAD(),GigaAMAdapter(Recognizer(runner.whisper,probe)),
                   hangup=access.hangup,clock_ms=ms,threshold_ms=runner.policy.threshold_ms,
                   pause_ms=runner.policy.pause_ms,**addr)
    speech.probe = probe
    speech.revisions = []

    def current():
        if not pipe.revoked.is_set():
            access.live()
        return flow.view(who,stopped=pipe.revoked.is_set())

    dialogue = Output(pipe,pool,runner.llm,LocalTTS(Voice(runner.piper.backend,wire)),
                      current=current,clock_ms=ms,timeout_ms=runner.policy.model_timeout_ms,
                      questions=flow.questions,individual=flow.individual,**addr)
    dialogue.wire = wire
    wire.speed = bind_speed(flow,who,speech,dialogue,case.service.dual,mark=probe.mark)
    if wire.speed.flags['revision']!=case.speed_revision:
        raise ValueError('Изменились параметры замера')
    tasks = []
    try:
        await pipe.start()
        consumer = asyncio.create_task(_receive(access,pipe,speech,dialogue,flow,ms))
        tasks = [consumer]
        if case.row['prior'].startswith('price_check') or case.row['interrupt']:
            try:
                await wire.prelude(consumer,runner.options.deadline)
            except Exception:
                probe.begin_control()
                probe.mark('miss',reason='prior_playback_required')
                case.receiver = False
                case.quality = False
                return
        drive = asyncio.create_task(wire.input())
        done = asyncio.create_task(wire.done.wait())
        tasks = [drive,consumer,done]
        async with asyncio.timeout(runner.options.deadline):
            await asyncio.wait((consumer,done),return_when=asyncio.FIRST_COMPLETED)
            if consumer.done():
                consumer.result()
            else:
                await asyncio.sleep(.035)
                if consumer.done():
                    consumer.result()
            if (consumer.done() and flow.individual is not None and flow.individual.dialogue.stopped
                    and any(e['event']=='physical_end' for e in probe.events) and not drive.done()):
                # Не подавать оставшуюся тишину в уже закрытую сторону соединения.
                drive.cancel()
            else:
                await drive
    except Exception as error:
        probe.mark('miss',reason=type(error).__name__)
        case.quality = False
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        stats = pipe.stats()
        if stats.rx.dropped_frames:
            probe.mark('word_loss',reason='rx_overflow')
        for ev in dialogue.trace:
            if ev['kind'] not in ('generate','draft_checked','authorized','voice','sent','playback_started',
                                  'playback_done','commit','play','release','waiting'):
                probe.mark('miss',reason=ev['kind'])
        wire.check_prior()
        if case.receiver and wire.first and wire.response:
            wire.observe()
        if not wire.done.is_set() and case.row['response']:
            probe.mark('unserved')
        await pipe.wait_drained()
        # Отдельный журнал синтетических ответов используется для содержательной оценки.
        # Никаких данных реальных звонков. Нельзя считать совпадение статусов оценкой речи.
        received = speech.final_sources()
        approvals = [dict(response=pair[0],generation=pair[1],answer=text)
                     for pair,text in wire.held.items() if pair!=wire.previous]
        print(json.dumps(dict(id=case.row['id'],attempt=who.attempt_id,
                              final=[item[3] for item in received],approvals=approvals,revisions=speech.revisions,
                              prior_response=wire.previous, prior_done=wire.previous_done,
                              played=wire.done.is_set(),lost_frames=stats.rx.dropped_frames,
                              reasons=[v['reason'] for v in probe.events if v['event']=='miss' and 'reason' in v],
                              answers=[e['kind'] for _,e in wire.sink.receipts() if e['id'] in
                                       {k[0] for k in wire.held}],
                              accepted_events=[r['kind'] for r in dialogue.trace]),ensure_ascii=False),flush=True)


class Engine(Models):
    def __init__(self,options,sinks):
        super().__init__(options)
        self.sinks = sinks

    def __call__(self,cases):
        async def run():
            pool=InferencePool(max_workers=3,max_pending=6)
            try:
                await asyncio.gather(*(one(c,self,s,pool) for c,s in zip(cases,self.sinks,strict=True)))
            finally:
                await pool.close()
        asyncio.run(run())


@contextmanager
def engine(options):
    with ExitStack() as stack:
        stack.enter_context(resource_guard(options.gpu_layers,single_line=options.load==1))
        sinks=[stack.enter_context(_receiver()) for _ in range(options.load)]
        runner=Engine(options,sinks)
        try:
            yield runner
        finally:
            runner.llm.backend._llama.close()
