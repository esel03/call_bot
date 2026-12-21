"""Continuous batching of independent structured completions on one llama.cpp GPU context."""

import atexit
import ctypes
import math
from collections import deque
from threading import Condition, Thread
from time import monotonic

from .qwen_schedule import BATCH, CONTEXT, MAX_WAITING, SLOTS, Work, select_batch


class BatchedDecoder:
    """Only the decode thread accesses the native context, KV slots and samplers."""

    def __init__(self, path, layers):
        import llama_cpp as ll
        from llama_cpp._internals import LlamaModel
        import numpy as np
        self.np = np
        self.ll = ll
        ll.llama_backend_init()
        model_params = ll.llama_model_default_params()
        model_params.n_gpu_layers = 0x7fffffff if layers == -1 else layers
        self.model = LlamaModel(path_model=str(path), params=model_params, verbose=False)
        params = ll.llama_context_default_params()
        params.n_seq_max = SLOTS
        params.n_ctx = SLOTS * CONTEXT
        params.n_batch = params.n_ubatch = BATCH
        params.n_threads = params.n_threads_batch = 4
        params.kv_unified = True
        self.ctx = ll.llama_init_from_model(self.model.model, params)
        if not self.ctx:
            self.model.close()
            raise RuntimeError('llama.cpp: cannot allocate parallel context')
        self.mem = ll.llama_get_memory(self.ctx)
        if not self.mem or ll.llama_n_seq_max(self.ctx) < SLOTS or ll.llama_n_ctx_seq(self.ctx) < CONTEXT:
            ll.llama_free(self.ctx)
            self.model.close()
            raise RuntimeError('llama.cpp: inadequate per-sequence capacity')
        self.vocab_size = ll.llama_vocab_n_tokens(self.model.vocab)
        self.batch = ll.llama_batch_init(BATCH, 0, 1)
        self.waiting = deque()
        self.condition = Condition()
        self.closed = False
        self.peak_sequences = 0
        self.multi_steps = 0
        self._running = 0
        self._background = None
        self.thread = Thread(target=self._serve, name='qwen-batch', daemon=True)
        self.thread.start()
        atexit.register(self.close)

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.thread.join()

    def create_completion(self, *, prompt, grammar, stop, max_tokens):
        if not prompt or not 1 <= max_tokens <= CONTEXT - len(prompt):
            raise ValueError('context overflow')
        work = Work(prompt, grammar, stop, max_tokens, monotonic() + 30)
        with self.condition:
            if self.closed:
                raise RuntimeError('Qwen decoder stopped')
            if getattr(stop,'speculative',False):
                if self.waiting or self._running:
                    return None
                self._background = stop
            elif self._background is not None:
                self._background.set()
            if len(self.waiting) >= MAX_WAITING:
                raise RuntimeError('Qwen queue full')
            self.waiting.append(work)
            self.condition.notify()
        return work.result.result(timeout=32)

    def _sampler(self, grammar):
        ll = self.ll
        rules = ll.llama_sampler_init_grammar(self.model.vocab, grammar._grammar.encode(),
                                              grammar._root.encode())
        if not rules:
            raise ValueError('llama.cpp rejected grammar')
        chain = ll.llama_sampler_chain_init(ll.llama_sampler_chain_default_params())
        ll.llama_sampler_chain_add(chain, rules)
        ll.llama_sampler_chain_add(chain, ll.llama_sampler_init_greedy())
        return chain

    def _finish(self, active, slot, answer=None, error=None):
        job = active[slot]
        if not self.ll.llama_memory_seq_rm(self.mem, slot, -1, -1):
            raise RuntimeError('KV slot could not be released')
        with self.condition:
            active.pop(slot)
            self._running = len(active)
            if job.stop is self._background:
                self._background=None
        if job.sampler:
            self.ll.llama_sampler_free(job.sampler)
        if error is not None:
            job.result.set_exception(error)
        else:
            job.result.set_result(None if job.cancelled() else answer)

    def _sample(self, job, index):
        # Greedy decoding: when the highest logit is legal, checking that one
        # candidate is exact. Otherwise let the grammar rank the full vocabulary.
        ll = self.ll
        logits = self.np.ctypeslib.as_array(ll.llama_get_logits_ith(self.ctx, index),
                                            shape=(self.vocab_size,))
        top = int(logits.argmax())
        candidate = ll.llama_token_data(top, float(logits[top]), 0.0)
        data = ll.llama_token_data_array(ctypes.pointer(candidate), 1, -1, True)
        ll.llama_sampler_apply(job.sampler, ctypes.byref(data))
        if data.size == 1 and data.selected == 0 and math.isfinite(candidate.logit):
            ll.llama_sampler_accept(job.sampler, top)
            return top
        # A forced JSON token is frequently the second or third choice. Only
        # accept a candidate if the grammar allows it. Fall back on ties at
        # the boundary so the full-vocabulary greedy result stays identical.
        indices = self.np.argpartition(logits, -33)[-33:]
        cutoff = float(logits[indices].min())
        candidates = (ll.llama_token_data * len(indices))()
        for row, idx in zip(candidates, sorted(indices.tolist())):
            row.id, row.logit = idx, float(logits[idx])
        subset = ll.llama_token_data_array(candidates, len(indices), -1, False)
        ll.llama_sampler_apply(job.sampler, ctypes.byref(subset))
        if 0 <= subset.selected < subset.size:
            choice = subset.data[subset.selected]
            if math.isfinite(choice.logit) and choice.logit > cutoff:
                ll.llama_sampler_accept(job.sampler, choice.id)
                return choice.id
        return ll.llama_sampler_sample(job.sampler, self.ctx, index)

    def _step(self, active):
        ll, batch = self.ll, self.batch
        batch.n_tokens = 0
        ready = []
        for slot, job, count in select_batch(active):
            for _ in range(count):
                i, pos = batch.n_tokens, job.consumed
                token = job.output[-1] if job.output else job.prompt[pos]
                batch.token[i], batch.pos[i] = token, pos
                batch.n_seq_id[i], batch.seq_id[i][0] = 1, slot
                job.consumed += 1
                batch.logits[i] = int(job.consumed >= len(job.prompt))
                if batch.logits[i]:
                    ready.append((slot, i))
                batch.n_tokens += 1
        if ll.llama_decode(self.ctx, batch) != 0:
            raise RuntimeError('llama.cpp failed to decode batch')
        self.peak_sequences = max(self.peak_sequences, len(active))
        self.multi_steps += int(len(active) > 1)
        for slot, i in ready:
            job = active[slot]
            if job.cancelled():
                self._finish(active, slot)
                continue
            token = self._sample(job, i)
            if ll.llama_vocab_is_eog(self.model.vocab, token):
                try:
                    text = self.model.detokenize(job.output).decode('utf-8')
                except UnicodeError as exc:
                    self._finish(active, slot, error=exc)
                    continue
                self._finish(active, slot, dict(choices=[dict(text=text, finish_reason='stop')],
                    usage=dict(prompt_tokens=len(job.prompt), completion_tokens=len(job.output),
                               total_tokens=len(job.prompt) + len(job.output))))
            else:
                job.output.append(token)
                if len(job.output) >= job.limit:
                    self._finish(active, slot)

    def _serve(self):
        active = {}
        failure = None
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed or self.waiting or active)
                    if self.closed:
                        return
                    for slot in range(SLOTS):
                        if not self.waiting:
                            break
                        if slot not in active:
                            active[slot] = self.waiting.popleft()
                            self._running = len(active)
                for slot, job in list(active.items()):
                    if job.cancelled():
                        self._finish(active, slot)
                    elif job.sampler is None:
                        try:
                            job.sampler = self._sampler(job.grammar)
                        except ValueError as exc:
                            self._finish(active, slot, error=exc)
                if active:
                    self._step(active)
        except Exception as exc:
            failure = exc
        finally:
            with self.condition:
                self.closed = True
                pending = list(self.waiting) + list(active.values())
                self.waiting.clear()
            for job in pending:
                if job.sampler:
                    self.ll.llama_sampler_free(job.sampler)
                job.result.set_exception(RuntimeError('Qwen decoder stopped', str(failure)))
            self.ll.llama_batch_free(self.batch)
            self.ll.llama_free(self.ctx)
            self.model.close()
