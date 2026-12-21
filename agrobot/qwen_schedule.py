"""Token budgets and request lifetime, independent of the inference runtime."""

from concurrent.futures import Future
from dataclasses import dataclass, field
from time import monotonic

SLOTS = 12
CONTEXT = 4096
BATCH = 512
MAX_WAITING = 24


@dataclass
class Work:
    prompt: list
    grammar: object
    stop: object
    limit: int
    expires: float
    result: Future = field(default_factory=Future)
    output: list = field(default_factory=list)
    consumed: int = 0
    sampler: object = None

    def cancelled(self):
        return self.stop.is_set() or monotonic() >= self.expires


def select_batch(active, budget=BATCH):
    """Emit one token per generating sequence, then fill remaining space fairly with prompts."""
    generating = [(slot, job, 1) for slot, job in active.items() if job.output]
    prompts = [(slot, job) for slot, job in active.items() if not job.output]
    budget -= len(generating)
    if budget < len(prompts):
        raise ValueError('insufficient token budget')
    rows = generating
    for i, (slot, job) in enumerate(prompts):
        count = min(len(job.prompt) - job.consumed, budget // (len(prompts) - i))
        rows.append((slot, job, count))
        budget -= count
    return rows
