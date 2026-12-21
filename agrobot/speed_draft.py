"""Предварительные локальные вычисления. Здесь нет API отправки звука или записи фактов."""
from copy import deepcopy
from dataclasses import dataclass
from threading import BoundedSemaphore, Event, Lock, Thread, Timer
from time import monotonic_ns
from uuid import uuid4
from weakref import finalize

from .dual import digest
from .dual_dialogue import DualDialogue

# A single background renderer in this process. No waiting list or parked requests.
_PIPER = BoundedSemaphore(1)
_MEMORY = Lock()
_BYTES = 0
_MAX = 12 * 1024 * 1024
_LIMITS = dict(restarts=2, ttl_ms=6000, map_ttl_ms=45000, audio_ms=8000,
               clip_bytes=768*1024, process_bytes=_MAX)


def limits(values):
    if (not isinstance(values,dict) or set(values)-set(_LIMITS)
            or any(type(v) is not int or v<1 or v>_LIMITS[k] for k,v in values.items())):
        return None
    return dict(_LIMITS,**values)


def _bytes(delta,maximum):
    global _BYTES
    with _MEMORY:
        if delta>0 and _BYTES+delta>min(maximum,_MAX):
            return False
        _BYTES+=delta
        return True


@dataclass(frozen=True)
class Choice:
    candidate: str
    source: str
    text: str
    audio: bytes | None
    expires: int
    voice: str
    valid: object


class Entry:
    def __init__(self,lifetime,voice,*,candidate=None):
        self.id=candidate or uuid4().hex
        self.expires=monotonic_ns()+lifetime*1_000_000
        self.voice=voice
        self.audio=self.answer=None
        self.stop=Event()
        self.stop.speculative=True
        self.timer=None

    def expire(self,speed):
        def retire():
            with speed.lock:
                if self is speed.draft:
                    speed._drop('expired')
                for k,v in list(speed.map.items()):
                    if v is self:
                        speed.map.pop(k).clear()
                        speed.note('candidate_discarded',candidate=self.id,reason='expired')
        self.timer=Timer(max(0,(self.expires-monotonic_ns())/1e9),retire)
        self.timer.daemon=True
        self.timer.start()

    def live(self):
        return not self.stop.is_set() and monotonic_ns()<self.expires

    def clear(self):
        self.stop.set()
        if self.timer:
            self.timer.cancel()
            self.timer=None
        if self.audio:
            _bytes(-len(self.audio),_MAX)
        self.audio=self.answer=None


def _question(q):
    if q is None:
        return None
    return {k:q[k] for k in ('path','item_id','reason','fields','text')}


def state(d,script=None,sources=None):
    """Fingerprint the read set without incrementing even a lazy queue version."""
    if d is None:
        return None
    with d.lock:
        return digest([d.channel,d.session,d.scope,d.plan,d.card,d.version,
                       list(d.queue.items()), list(d.pending.items()),list(d.recheck.items()),
                       sorted(d.deferred,key=str),list(d.attempts.items()),d.stopped,
                       d.closed,d._played,d._interrupted,None if d.free else _question(d._selected),
                       len(d.turns), d.deliveries[-1:], script,sources])


def _map_state(d,script,sources):
    # A player receipt does not change the dependencies of an unanswered plan question.
    return digest([d.session,d.scope,d.plan,d.card,d.version,list(d.queue.items()),
                   list(d.pending.items()),list(d.recheck.items()),sorted(d.deferred,key=str),
                   d.closed,d.stopped,script,sources])


def _copy(d):
    # Never duplicate a provider, its credentials or a future. Preserve graph aliases
    # (pending changes and history refer to the same dict in the real dialogue).
    copy=DualDialogue(d.plan,scope=d.scope,session_id=d.session,channel=d.channel)
    data={k:v for k,v in vars(d).items() if k not in ('dual','lock','jobs','_closed_event')}
    vars(copy).update(deepcopy(data))
    return copy


def _nearest(d):
    if d.closed or d.stopped or d.free:
        return {}
    copy=_copy(d)
    copy.pending.clear()
    copy.recheck.clear()
    results={}
    for _ in range(2):
        question=copy._choose()
        if not question or question['fields']:
            break
        addr=question['path'],question['item_id']
        record=copy.queue.pop(addr,None)
        if record is None:
            break
        if not any((q['path'],q['item_id'])==addr for q in d.plan['questions']):
            continue
        if (question['reason']!='expired' and not any(c.isdigit() for c in question['text'])
                and len(question['text'])<=300):
            results[digest([record,question])]=question
    return results


def _render(speed,entry,synth,text,source,turn):
    if not entry.live():
        return
    tags=dict(candidate=entry.id,source=source,turn=turn)
    speed.note('piper_start',**tags)
    try:
        data=synth(text,entry.stop)
        speed.note('piper_end',**tags)
        with speed.lock:
            if (not entry.live() or not speed.enabled or entry.voice!=synth.voice_key
                    or source!='map' and (speed._final is not None or entry is not speed.draft)):
                speed.note('miss',reason='synthesis_late',**tags)
                return
            lim=speed.budget
            if (type(data) is not bytes or not data or not any(data) or len(data)%2
                    or len(data)>lim['clip_bytes'] or len(data)*1000>2*synth.sample_rate*lim['audio_ms']
                    or not _bytes(len(data),lim['process_bytes'])):
                speed.note('miss',reason='audio_limit',**tags)
                return
            entry.audio=data
    except Exception:
        speed.note('miss',reason='synthesis_failed',**tags)


def clear_map(speed):
    for entry in speed.map.values():
        entry.clear()
    speed.map.clear()
    speed.map_state=None


def prime(speed,dialogue,synth,script=None,sources=None):
    if not (speed.enabled and speed.flags.get('plan') and speed.budget and dialogue and synth):
        return False
    with speed.lock,dialogue.lock:
        if not speed.enabled or not speed.flags.get('plan'):
            return False
        speed.synth=synth
        base=_map_state(dialogue,script,sources)
        nearest=_nearest(dialogue)
        if base!=speed.map_state:
            clear_map(speed)
        speed.map_state=base
        for key,entry in list(speed.map.items()):
            if key not in nearest or not entry.live() or entry.voice!=synth.voice_key:
                speed.map.pop(key).clear()
        missing=[(k,q) for k,q in nearest.items() if k not in speed.map]
        if not missing or speed.draft is not None or not _PIPER.acquire(blocking=False):
            return False
        items=[]
        for k,q in missing:
            entry=Entry(speed.budget['map_ttl_ms'],synth.voice_key)
            speed.map[k]=entry
            entry.expire(speed)
            items.append((entry,q['text']))
    def render():
        try:
            for entry,text in items:
                _render(speed,entry,synth,text,'map',None)
        finally:
            _PIPER.release()
    try:
        Thread(target=render,daemon=True,name='private-map').start()
    except Exception:
        _PIPER.release()
        clear_map(speed)
        return False
    return True


def capture(speed,d,script=None,sources=None):
    """Observe initial state synchronously before the real final mutates its own queue."""
    with speed.lock,d.lock:
        speed.before_map=_map_state(d,script,sources)


def take(speed,dialogue,text,script=None,sources=None):
    if not (speed.enabled and speed.budget and dialogue):
        return None
    d=dialogue
    with speed.lock,d.lock:
        if (not speed._final or speed._final[1][0]!=digest(text)
                or d.closed or d.stopped or not d.turns or d.turns[-1]['text']!=text
                or str(d.turns[-1]['turn_id'])!=str(speed._turn)):
            return None
        q=d.selected
        result=_semantic(speed,d,text,script)
        if not result and q and not q['fields'] and speed.before_map and speed.map_state==speed.before_map:
            record=d.queue.get((q['path'],q['item_id']))
            k=digest([record,_question(q)])
            entry=speed.map.get(k)
            if (record and entry and entry.live() and entry.audio and speed.synth
                    and entry.voice==speed.synth.voice_key and _question(q)==d._choose()):
                result=entry,'map',q['text']
        if not result:
            return None
        entry,source,reply=result
        if speed.mode!='active':
            if source=='map':
                speed.note('candidate_discarded',candidate=entry.id,source=source,reason='observe')
            clear_map(speed)
            speed._drop('observe')
            return None
        after=state(d,script,sources)
        def current():
            if d.free and d.selected and d.selected['text']!=reply:
                return False
            return (state(d,script,sources)==after and
                    (source=='early_text' or speed.synth is not None and speed.synth.voice_key==entry.voice))
        choice=Choice(entry.id,source,reply,entry.audio if source!='early_text' else None,
                      entry.expires,entry.voice,current)
        # Transfer the reservation rather than releasing it while the selected
        # clip may still be held by the transport or its first-frame check.
        if choice.audio:
            finalize(choice,_bytes,-len(choice.audio),_MAX)
            entry.audio=None
        speed.selected=choice
        if speed.draft is not None:
            speed.draft.clear()
            speed.draft=None
            speed._stable=None
        clear_map(speed)
        return choice


_QWEN=BoundedSemaphore(1)


def _effect(d):
    # Citation offsets and generated UUIDs may differ between prefix and final.
    # Compare business values, versions, obligations and the entire action, not those transport IDs.
    return digest([d.scope,d.plan,d.card,d.version,d.stopped,d.closed,d.free,
                   list(d.queue.items()), list(d.recheck.items()),sorted(d.deferred,key=str),
                   list(d.attempts.items()),[(k,v['value'],v['unit'],v['version']) for k,v in d.pending.items()],
                   [(c['field'],c['item_id'],c['version'],c['value'],c.get('unit'),c['status'])
                    for c in d.changes],d._choose()])


def builder(dialogue,text,backend,script=None,sources=None):
    """Produce a capability-limited calculation. No .final, review, tool or transport call."""
    if dialogue is None or backend is None:
        return None
    d=dialogue
    with d.lock:
        if d.closed or d.stopped or d._selected:
            return None
        before=state(d,script,sources)
        copy=_copy(d)
        rules,refs=deepcopy(script or {}),deepcopy(sources or [])
    def compute(stop):
        from .dual_dialogue import approved_reply
        from .dual_free import prepare,generate
        from .dual_quotes import words,_COMMAND,_FORBID
        if not text or not text.isprintable() or _COMMAND.search(text) or _FORBID.search(words(text)):
            raise ValueError('unsafe_intent')
        # A local projection, never a business final. Placeholder revisions stay on this copy.
        turn=dict(turn_id=uuid4().hex,number=len(copy.turns)+1,revision=0,role='subscriber',text=text)
        copy._reselected=copy._quiet=False
        copy._mentions_by_turn={}
        copy._focus=(copy._played['path'],copy._played['item_id']) if copy._played else None
        copy._apply_local(turn)
        if stop.is_set() or copy.stopped:
            raise ValueError('cancelled')
        q=copy._choose()
        if copy.free:
            request=prepare(copy,text,rules)
            # Only local, already approved excerpts. No source lookup or external reads.
            if isinstance(refs,list):
                excerpts=[r['excerpt'][:300] for r in refs if type(r) is dict and r.get('approved') is True
                          and type(r.get('excerpt')) is str and not _COMMAND.search(r['excerpt'])]
                if excerpts:
                    request['references']=excerpts[:3]
            reply=generate(backend,request,stop)
        elif q:
            approved=dict(q,id=digest([copy.scope,q])[:24])
            reply=approved_reply(backend,approved,copy.plan['profile'],rules,text,stop)['text']
            if reply!=q['text']:
                raise ValueError('unapproved_question')
        else:
            raise ValueError('no_action')
        return dict(text=reply,before=before,after=_effect(copy),question=q,
                    kind='free' if copy.free else 'question')
    return compute


def start(speed,build,synth):
    if not (speed.budget and speed.flags.get('text') and build and
            speed.runs<=speed.budget['restarts'] and speed._stable):
        return
    if not _QWEN.acquire(blocking=False):
        speed.note('miss',reason='qwen_busy')
        return
    speed.runs+=1
    entry=Entry(speed.budget['ttl_ms'],synth.voice_key if synth else None,candidate=speed._stable['id'])
    speed.draft=entry
    entry.expire(speed)
    if synth:
        speed.synth=synth
    tags=dict(candidate=entry.id,turn=speed._turn)
    def generate():
        try:
            if not entry.live():
                return
            speed.note('qwen_start',**tags)
            answer=build(entry.stop)
            speed.note('qwen_end',**tags)
            with speed.lock:
                if not entry.live() or speed.draft is not entry or speed._final is not None:
                    return
                entry.answer=answer
                render=speed.flags.get('audio') and synth is not None
                if render:
                    # An unfinished warm-up must never queue the current reply.
                    for cached in speed.map.values():
                        if not cached.audio:
                            cached.stop.set()
        except Exception:
            speed.note('miss',reason='generation_failed',**tags)
            return
        finally:
            _QWEN.release()
        if render:
            if not _PIPER.acquire(blocking=False):
                speed.note('miss',reason='piper_busy',**tags)
                return
            try:
                _render(speed,entry,synth,answer['text'],'semantic_audio',tags['turn'])
            finally:
                _PIPER.release()
    try:
        Thread(target=generate,daemon=True,name='private-answer').start()
    except Exception:
        _QWEN.release()
        entry.clear()
        speed.draft=None


def _semantic(speed,d,text,script):
    from .dual_free import prepare,validate
    e=speed.draft
    if not e or not e.live() or not e.answer or not speed._stable or speed._stable['id']!=e.id:
        return None
    a=e.answer
    if a['before']!=speed.before_draft or a['after']!=_effect(d):
        return None
    if d.free and a['kind']=='free' and not d.selected:
        try:
            validate(a['text'],prepare(d,text,script))
        except ValueError:
            return None
    elif (a['kind']!='question' or not d.selected or _question(d.selected)!=a['question']
          or d.selected['text']!=a['text']):
        return None
    if (speed.flags.get('audio') and e.audio and speed.synth
            and e.voice==speed.synth.voice_key):
        return e,'semantic_audio',a['text']
    return e,'early_text',a['text']
