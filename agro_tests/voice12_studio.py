"""Изолированное измерение Duplex. Реальные веса и приёмник, без запуска исходящих звонков."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from hashlib import sha256
import json
import socket
import struct
from threading import Barrier, local
from time import monotonic_ns, sleep

from cloud.studio.phone_api import Conversation, narrow
from cloud.studio.phone_dialogue import PhoneDialogue
from cloud.studio.phone_stream import Duplex, HANGUP, PCM_HEADER, ZERO, samples, wave_data
from voice12_engine import _receiver
from voice12_models import studio as models
from voice12_prelude import prelude
from voice12_run import study


def prior_required(row):
    return row['prior'].startswith('price_check') or row['interrupt']


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        piece = sock.recv(size-len(data))
        if not piece:
            raise EOFError
        data.extend(piece)
    return bytes(data)


def reset(sink):
    sink.reset()
    deadline = monotonic_ns() + 2_000_000_000
    while not sink.empty_receipt(sink.epoch):
        if monotonic_ns() >= deadline:
            raise TimeoutError('Нет ответа от проигрывателя')
        sleep(.005)


class Monitor:
    """Различать доставку кадра, слышимый сигнал и подтверждение конца плеером."""
    def __init__(self, sink, phone, case):
        self.sink, self.phone, self.case = sink, phone, case
        reset(sink)
        self.flush = phone._flush_id
        self.start = monotonic_ns()
        self.received = len(sink.events)
        self.proofs = {}
        self.done = False
        self.approvals = []
        self.control = None
        self.control_epoch = self.control_token = None
        self.control_started = False
        self.prior = None
        self.prior_started = False
        self.prior_heard = False
        self.prior_ready = not prior_required(case.row)
        self.initial = self.start

    def frame(self, block):
        phone = self.phone
        with phone.speed.lock:
            if self.flush != phone._flush_id:
                self.flush = phone._flush_id
                self.sink.reset()
                self.case.trace.mark('flush')
            proof = phone._playback
            if proof and proof.response not in self.proofs:
                self.proofs[proof.response] = proof
                if not self.prior_ready:
                    self.prior = proof
                else:
                    self.approvals.append(dict(response=proof.response, generation=proof.generation, answer=phone._said))
            # У завершения разговора нет вопроса в карточке. Измеряем такой
            # ответ отдельно. Его маркеры не вызывают Dialogue.playback.
            if self.prior_ready and proof is None and not self.control and block != ZERO:
                sent = [r for r in self.case.trace.events if r['event']=='first_sent']
                if len(sent)==1 and sent[0].get('response_id'):
                    self.control = self.case.trace.delivery(sent[0]['response_id'],sent[0]['generation'])
                    if self.control:
                        self.control_epoch, self.control_token = self.sink.epoch, phone._guard_token
                        self.sink.marker(self.control['response_id'],'start',self.control['generation'])
            markers = proof.observe(block) if proof else ()
            self.sink.push(block, markers)
        self.confirm()

    def confirm(self):
        for stamp, data in self.sink.events[self.received:]:
            self.received += 1
            if 'marker' not in data or data.get('epoch')!=self.sink.epoch:
                continue
            marker = data['marker']
            if (self.control and self.control['response_id']==marker['id']
                    and self.control['generation']==marker['generation'] and self.control_epoch==self.sink.epoch):
                start = marker['kind']=='start'
                kind = 'playback_started' if start else 'playback_done'
                if self.done or start == self.control_started:
                    continue
                if self.control_token:
                    if not self.phone.speed.receipt(self.control_token,kind):
                        self.case.trace.mark('miss',reason='control_rejected')
                        continue
                else:
                    self.case.trace.mark(kind,stamp,**self.control)
                self.control_started = True
                self.done = not start
                continue
            proof = self.proofs.get(marker['id'])
            if not proof or proof is not self.phone._playback or not proof.ack(marker):
                self.case.trace.mark('miss',reason='receipt_rejected')
                continue
            if proof is self.prior:
                self.prior_started = True
                self.prior_heard = marker['kind']=='end'
                continue
            # Только при отключённом ускорении. В остальных случаях пишет сам Speed.receipt.
            if proof.gate is None:
                tags = self.case.trace.delivery(proof.response, proof.generation)
                self.case.trace.mark('playback_started' if marker['kind']=='start' else 'playback_done',
                                     stamp, **(tags or {}))
            if marker['kind']=='end':
                self.done = True

    def finish(self,complete):
        if self.control and complete and self.control_epoch==self.sink.epoch:
            self.sink.marker(self.control['response_id'],'end',self.control['generation'])
        if complete:
            # Как в живом потоке, не оставляем один кадр перед порогом старта 40 мс.
            self.sink.push(ZERO)
            self.sink.push(ZERO)
        deadline = monotonic_ns()+2_000_000_000
        while (self.approvals or self.control) and not self.done and monotonic_ns() < deadline:
            self.confirm()
            sleep(.01)
        sent = next((e['t_ns'] for e in self.case.trace.events if e['event']=='first_sent'),None)
        actual = self.sink.audible(after=max(self.start,sent or 0)) if sent or not self.prior else []
        if self.prior and not self.prior_heard:
            old = [t for t in self.sink.audible(after=self.start) if not sent or t<sent]
            if old:
                self.case.trace.mark('last_heard',old[-1],response_id=self.prior.response)
        self.case.receiver = True
        if actual:
            tags = self.control or {}
            if len(self.approvals) == 1:
                proof = self.proofs[self.approvals[0]['response']]
                tags = self.case.trace.delivery(proof.response,proof.generation) or {}
            self.case.trace.mark('heard',actual[0],**tags)
            self.case.trace.mark('last_heard',actual[-1],**tags)
        if self.case.row['response'] and (not self.done or not actual):
            self.case.trace.mark('unserved',reason='no_receipt' if not self.done else 'inaudible')
            self.case.quality = False
        if (self.phone.last_kind=='goodbye' and self.case.row['mode']=='free'
                and self.phone.individual is not None and not self.phone.individual.stopped):
            self.case.trace.mark('miss',reason='no_free_response')
            self.case.quality = False


def prepare_turn(case,phone,wire,pipe,sock,timeout):
    """Проверка цены требует настоящей предыдущей сверки в той же сессии и плеере."""
    path,_ = prelude(case.wav.parent)
    payload = samples(narrow(path.read_bytes()))
    deadline = monotonic_ns()+timeout
    offset = 0
    complete = case.row['prior']=='price_check_heard'
    while monotonic_ns()<deadline:
        kind,size = struct.unpack('!BH',read_exact(sock,3))
        if not kind:
            break
        if kind != 0x10 or size!=320:
            raise ValueError('Нарушена граница подготовительного кадра')
        wire.frame(read_exact(sock,size))
        block = payload[offset:offset+320].ljust(320,b'\0')
        sock.sendall(PCM_HEADER+block)
        offset += 320
        if wire.prior_started and wire.sink.audible(after=wire.initial):
            question = next((entry for entry in phone.individual.deliveries
                             if entry['response_id']==wire.prior.response and entry['kind']=='playback_started'),None)
            if not question or not any(field['field']=='offers.price' and field['item_id']=='P1'
                                       and field['value']==15000 for field in question['fields']):
                break
            if complete and not (wire.prior_heard and pipe.answered):
                continue
            if not complete and wire.prior_heard:
                break
            wire.prior_ready = True
            wire.start = monotonic_ns()
            case.control_started = True
            return
        if pipe.answered and not wire.prior:
            break
    case.trace.mark('miss',reason='prior_playback_required')
    raise ValueError('Нет подтверждённой предварительной сверки цены')


def play(case, phone, wire, pipe, sock, timeout):
    wav = case.wav.read_bytes()
    if sha256(wav).hexdigest() != case.row['sha256']:
        raise ValueError('Изменён контрольный вход')
    payload = samples(narrow(wav))
    sock.settimeout(3)
    if not wire.prior_ready:
        prepare_turn(case,phone,wire,pipe,sock,timeout)
    deadline = monotonic_ns()+timeout
    offset = 0
    end = case.row['physical_end']
    previous = pipe.answered
    # PCM16 8 кГц занимает 1 байт на исходный отсчёт 16 кГц.
    while monotonic_ns() < deadline:
        kind,size = struct.unpack('!BH',read_exact(sock,3))
        if not kind:
            break
        if kind != 0x10 or size != 320:
            raise ValueError('Нарушена граница кадра')
        wire.frame(read_exact(sock,size))
        if pipe.answered>previous and not pipe.output and pipe.call.status=='listening' and pipe.call.turns>int(bool(wire.prior)):
            break
        block = payload[offset:offset+320].ljust(320,b'\0') if offset<len(payload) else ZERO
        now = monotonic_ns()
        sock.sendall(PCM_HEADER+block)
        if offset == 0:
            case.trace.mark('rx_start',now-20_000_000)
        onset = case.row['speech_samples'][0][0]
        if wire.prior and not wire.prior_heard and offset <= onset < offset+320:
            case.trace.mark('resumed',now-(offset+320-onset)*62_500)
        if offset < end <= offset+320:
            case.trace.mark('rx_last_voice',now)
            case.trace.mark('physical_end',now-(offset+320-end)*62_500)
        offset += 320
    else:
        case.trace.mark('miss',reason='deadline')
    if offset < end:
        case.trace.mark('word_loss',reason='early_disconnect')
    wire.finish(pipe.answered>previous and not pipe.output and pipe.call.status=='listening')
    if wire.prior and case.row['prior']!='price_check_heard':
        deliveries = phone.individual.deliveries
        if (wire.prior_heard or not any(e['kind']=='playback_aborted' and
                e['response_id']==wire.prior.response for e in deliveries)):
            case.trace.mark('miss',reason='previous_answer_not_cut')
            case.quality = False


def run_case(case, phone, sink, options, start):
    call = Conversation(case.cid,phone)
    pipe = Duplex(call,narrow,False)
    wire = Monitor(sink,phone,case)
    with ThreadPoolExecutor(max_workers=1) as background, ExitStack() as stack:
        left, right = socket.socketpair()
        stack.enter_context(left)
        stack.enter_context(right)
        start.wait(timeout=20)
        timeout = int(options.deadline*1e9)
        future = background.submit(pipe.exchange,left,wave_data(b''))
        try:
            play(case,phone,wire,pipe,right,timeout)
        finally:
            with suppress(OSError):
                right.sendall(HANGUP)
            right.close()
            future.result(timeout=30)
    if phone.speed.counts['observer_failed']:
        raise ValueError('Не принята техническая метка')
    if pipe.cut:
        case.trace.mark('barge_in')
    if call.turns!=1+int(bool(wire.prior)):
        case.trace.mark('miss',reason='unexpected_turns')
    # Отдельный поток только для вымышленных примеров. Технический журнал не содержит текста.
    print(json.dumps(dict(id=case.row['id'],attempt=phone.session,final=[phone._last_input],
                          approvals=wire.approvals,played=wire.done,turns=call.turns,
                          control=phone._said if wire.control else None,
                          answered=pipe.answered,kind=phone.last_kind),ensure_ascii=False),flush=True)


class Rig:
    def __init__(self, target, sinks, options):
        self.target, self.sinks, self.options = target, sinks, options
        self.environment = dict(target.environment,receiver='AudioWorklet',transport='Duplex')
        self.active = local()
        target.speed_observer = self.observer

    def observer(self, session, channel):
        if channel != self.options.channel:
            raise ValueError('Другой голосовой канал')
        case = self.active.case
        case.trace.series.update(session=session,attempt=session)
        def observe(**record):
            if case.control_started:
                return case.trace.mark(**record)
        return observe

    def one(self, case, sink, start):
        self.active.case = case
        case.control_started = not prior_required(case.row)
        phone = PhoneDialogue(self.target,case.service,case.cid,case.version,
                              manager_version=case.view['manager_version'],
                              dual_example=None if case.variant=='А' else study(case.row),
                              channel=self.options.channel)
        try:
            if case.variant=='А' and (phone.individual is not None or phone.speed.enabled):
                raise ValueError('В контрольной группе включена новая функция')
            if phone.speed.flags['revision']!=case.speed_revision:
                raise ValueError('Изменились параметры замера')
            run_case(case,phone,sink,self.options,start)
        except Exception as error:
            reason = type(error).__name__
            if str(error)=='request_id: генерация отменена или истекло время ожидания':
                reason = 'generation_interrupted_or_timed_out'
            case.trace.mark('miss',reason=reason)
            case.quality = False
            if case.row['response'] and not any(e['event']=='unserved' for e in case.trace.events):
                case.trace.mark('unserved')
            print(json.dumps(dict(id=case.row['id'],error=reason),ensure_ascii=False),flush=True)
        finally:
            phone.close()
            end = monotonic_ns()+10_000_000_000
            while phone.dual_pending and monotonic_ns()<end:
                sleep(.01)
            if phone.dual_pending:
                raise TimeoutError('Итоговая проверка ещё выполняется')
            del self.active.case

    def __call__(self, cases):
        # А использует прежний локальный путь. Не выдаём учебную карту за
        # состоявшуюся сверку. Сохраняем состав группы и все строки в отчёте.
        if any(c.variant=='А' and prior_required(c.row) for c in cases):
            for case in cases:
                why = ('legacy_no_prior_map' if prior_required(case.row)
                       else 'incomplete_legacy_group')
                case.trace.mark('miss',reason=why)
                if case.row['response']:
                    case.trace.mark('unserved',reason=why)
            return
        start = Barrier(len(cases))
        with ThreadPoolExecutor(max_workers=len(cases)) as pool:
            jobs = [pool.submit(self.one,case,sink,start) for case,sink in zip(cases,self.sinks,strict=True)]
            for job in jobs:
                job.result()


@contextmanager
def rig(options, channel):
    if options.channel!=channel:
        raise ValueError('Неверный голосовой канал')
    with ExitStack() as stack:
        sinks = [stack.enter_context(_receiver()) for _ in range(options.load)]
        target = stack.enter_context(models(options))
        yield Rig(target,sinks,options)


def studio(options):
    return rig(options,'studio')
