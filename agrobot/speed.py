"""Арбитр одной голосовой сессии. Не владеет очередью, БД контактов или транспортом."""
from collections import Counter, deque
from threading import RLock
from time import monotonic_ns
from uuid import uuid4

from .dual import digest
from . import speed_monitor
from .speed_settings import read_settings, watch


def _safe_key(value):
    return type(value) in (str,int) and bool(str(value).strip()) and len(str(value))<=192


class Speed:
    """One generation may emit frames, and only the owner may bind its delivery receipt."""
    def __init__(self, dual, campaign, channel, identity, capabilities, *, mark=None, reset=None, limits=None):
        self.lock = RLock()
        self._mark, self._reset = mark, reset
        self._closed = False
        self._dual, self._campaign, self._channel = dual, campaign, channel
        self._identity = digest([campaign,channel,identity])
        self._caps = dict(capabilities)
        from .speed_draft import limits as validated
        self.budget = validated({} if limits is None else limits)
        self.map = {}
        self.draft = self.before_draft = None
        self.runs = 0
        self.map_state = self.before_map = self.synth = self.selected = None
        self._turn = self._last = self._final = self._stable = self._permit = None
        self._finished = set()
        self._rev = self._chunk = -1
        self._answers = set()
        self._tries = 0
        self.counts = Counter()
        self.events = deque(maxlen=256)
        self.flags = dict(enabled=False,mode='off')
        self._unsubscribe = None
        valid = (dual and identity.get('owner') == dual.owner and _safe_key(campaign)
                 and channel in ('studio','browser','engine')
                 and all(_safe_key(identity.get(k)) for k in ('owner','contact','attempt','line','session')))
        if valid:
            self._unsubscribe = watch(dual, campaign, channel, self._changed)
            self._refresh()

    def _refresh(self):
        try:
            self.flags = read_settings(self._dual,self._campaign,self._channel,self._caps)
        except Exception:
            self.flags = dict(mode='off',enabled=False,reasons=['settings_unavailable'])

    def _changed(self):
        with self.lock:
            if not self._closed:
                self.invalidate('policy')
                self._refresh()

    @property
    def enabled(self):
        return (not self._closed and self.flags.get('enabled') is True
                and not speed_monitor.tripped(self._dual,self._campaign))

    @property
    def mode(self):
        return self.flags.get('mode','off') if self.enabled else 'off'

    def note(self, event, **meta):
        with self.lock:
            data = dict(event=event,t_ns=monotonic_ns(),turn=self._turn)
            data.update(meta)
            self.counts[event] += 1
            speed_monitor.record(self._dual,self._campaign,self._channel,event,meta.get('source'))
            # IDs used by the line can contain arbitrary input. Only ephemeral ordinals enter diagnostics.
            self.events.append({k:v for k,v in data.items() if k not in ('turn','response_id')})
            if self._mark:
                try:
                    self._mark(**data)
                except Exception:
                    self.counts['observer_failed'] += 1

    def begin(self,turn):
        with self.lock:
            if (not self.enabled or not _safe_key(turn) or turn in self._finished
                    or self._turn == turn or len(self._finished)>=2048):
                return False
            self.invalidate('new_speech')
            self._turn = turn
            self.runs = self._tries = 0
            self._rev = self._chunk = -1
            return True

    def _signature(self, context):
        return digest([self._identity,self.flags.get('revision'),context])

    def _drop(self, reason):
        if self.draft is not None:
            self.draft.clear()
            self.draft=None
        if self._stable is not None:
            self.note('candidate_discarded',candidate=self._stable['id'],reason=reason)
            self._stable = None

    def partial(self,turn,rev,chunk,text,context,build=None,synth=None):
        with self.lock:
            if (not self.enabled or not self.flags.get('partial') or turn != self._turn
                    or turn is None or self._final is not None or type(rev) is not int
                    or type(chunk) is not int or rev<=self._rev or chunk<=self._chunk):
                return False
            self._rev, self._chunk = rev,chunk
            self.note('partial',revision=rev,chunk=chunk)
            if type(text) is not str or not text.strip() or len(text)>2048:
                self._drop('unreadable')
                self._last = None
                return False
            pair = digest(text),self._signature(context)
            if pair != self._last:
                self._drop('changed')
                self._last = pair
                return False
            if self._stable is not None:
                self._stable['latest'] = rev
                return False
            self._stable = dict(id=uuid4().hex,pair=pair,origin=rev,latest=rev)
            self.note('stable',candidate=self._stable['id'],revision=rev)
            from .speed_draft import start
            start(self,build,synth)
            return True

    def final(self,turn,rev,text,context):
        with self.lock:
            if (not self.enabled or turn is None or self._turn!=turn or self._final is not None
                    or type(rev) is not int or rev<=self._rev or type(text) is not str):
                return False
            self.note('final',revision=rev)
            pair = digest(text),self._signature(context)
            if self._stable and (self._stable['pair']!=pair or self._stable['latest']!=self._rev):
                self._drop('final_changed')
            self.before_draft=context.get('draft') if isinstance(context,dict) else None
            if self.draft and not self.draft.answer:
                self._drop('not_ready')
            elif self.draft and not self.draft.audio and self.flags.get('audio'):
                self.note('miss',candidate=self.draft.id,reason='audio_not_ready')
            self._final = (rev,pair)
            return True

    def _release(self, reason, *, reset=True):
        prior,self._permit = self._permit,None
        if prior:
            self.note('revoke',reason=reason,**prior['tags'])
            if reset and self._reset:
                try:
                    self._reset()
                except Exception:
                    self._emergency('reset_failed')

    def _emergency(self,reason):
        # A detected local inconsistency is distinct from an unsolicited stale packet.
        self.note('safety_stop',reason=reason)
        self.flags=dict(mode='off',enabled=False)
        speed_monitor.stop(self._dual,self._campaign)
        self.invalidate('unsafe_delivery')

    def invalidate(self,reason='interrupt'):
        with self.lock:
            from .speed_draft import clear_map
            self._release(reason)
            self._drop(reason)
            self.before_map=self.selected=None
            if reason not in ('new_speech',):
                clear_map(self)
            if self._turn is not None:
                self._finished.add(self._turn)
            self._turn = self._last = self._final = None

    def authorize(self,turn,response_id,generation,*,current=lambda:True,choice=None):
        with self.lock:
            if (not self.enabled or self._turn != turn or self._final is None
                    or type(generation) is not int or generation<0 or not _safe_key(response_id)
                    or response_id in self._answers or self._permit or self._tries>=2):
                return None
            self._tries += 1
            if current() is not True or self._turn != turn:
                return None
            # A different worker may have changed the policy without a local notification.
            fresh=read_settings(self._dual,self._campaign,self._channel,self._caps,fast=True)
            if not fresh.get('enabled') or fresh.get('revision')!=self.flags.get('revision'):
                self.invalidate('policy')
                self.flags=fresh
                return None
            if choice is not None and (choice is not self.selected or self.mode!='active'
                        or choice.expires<=monotonic_ns() or not choice.valid()):
                self.note('miss',reason='choice_changed')
                self.selected=None
                return None
            token = uuid4().hex
            tags = dict(candidate=uuid4().hex, response_id=response_id, generation=generation,source='regular')
            if choice is not None:
                tags.update(candidate=choice.candidate,source=choice.source)
            self.selected=None
            self._answers.add(response_id)
            self._permit = dict(token=token,tags=tags,first=False,started=False,
                                expires=monotonic_ns()+30_000_000_000,
                                until=choice.expires if choice else None,
                                current=choice.valid if choice else None)
            self.note('authorized',**tags)
            return token

    def retry_regular(self,turn):
        """One retry of the committed turn. No new final, projection, or provider call."""
        with self.lock:
            if (not self.enabled or self._turn!=turn or self._final is None
                    or self._permit is not None or self._tries!=1):
                return False
            self.selected=self.before_map=None
            self._drop('regular_retry')
            self.note('retry')
            return True

    def frame(self,token,send,*,current=lambda:True,deferred=False):
        # The same lock linearizes cancellation, the last local check and a bounded frame write.
        with self.lock:
            p = self._permit
            if not p or token!=p['token'] or not self.enabled:
                return False
            stale = (not p['first'] and p['current'] and
                     (monotonic_ns()>=p['until'] or not p['current']()))
            if stale or monotonic_ns()>p['expires'] or current() is not True or p is not self._permit:
                if p is self._permit:
                    if p['first']:
                        self.invalidate('interrupted')
                    else:
                        self._release('stale')
                return False
            try:
                send()
            except BaseException:
                self.invalidate('send_failed')
                raise
            if not p['first']:
                p['first'] = True
                if not deferred:
                    self.sent(token)
            return True

    def sent(self,token):
        with self.lock:
            p=self._permit
            if not p or token!=p['token'] or not p['first'] or p.get('sent'):
                return False
            p['sent']=True
            self.note('first_sent',**p['tags'])
            return True

    def receipt(self,token,kind,*,apply=None):
        with self.lock:
            p = self._permit
            if not p or p['token']!=token or monotonic_ns()>p['expires'] or not self.enabled:
                return False
            if kind=='playback_aborted':
                self.invalidate('aborted')
                return True
            if not p.get('sent'):
                return False
            if kind!=('playback_done' if p['started'] else 'playback_started'):
                return False
            if apply is not None and not apply():
                self._emergency('delivery_mismatch')
                return False
            if kind=='playback_started' and not p['started']:
                p['started']=True
            elif kind=='playback_done' and p['started']:
                self._permit = None
                self._tries = 2
                self._finished.add(self._turn)
            else:
                return False
            self.note(kind,**p['tags'])
            return True

    def close(self):
        with self.lock:
            if self._closed:
                return
            self._closed=True
            self.invalidate('close')
            unsubscribe,self._unsubscribe=self._unsubscribe,None
        if unsubscribe:
            unsubscribe()
