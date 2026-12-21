"""Training receipts. PBX output, delivery to socket, and player drain are distinct."""
from uuid import uuid4


class PlaybackProof:
    """Match the two SLIN legs for this question, then wait for the foreground player.

    Any changed or missing frame invalidates the chain. Neither an Asterisk
    write nor a timeout can produce a delivery receipt by itself.
    """

    def __init__(self, dialogue, question_id, pcm, *, generation=None, response_id=None):
        self.dialogue = dialogue
        self.question = question_id
        self.response = response_id or uuid4().hex
        self.index = self.acks = 0
        self.generation = dialogue._generation+1 if generation is None else generation
        self.valid = dialogue.sent(question_id, self.response, generation=self.generation)
        self.frames = [pcm[n:n+320].ljust(320, b'\0') for n in range(0, len(pcm), 320)]
        voiced = [i for i, block in enumerate(self.frames) if block != bytes(320)]
        self.frames = self.frames[voiced[0]:voiced[-1]+1] if voiced else []
        self.marks = []
        self.gate = None

    def observe(self, block):
        if not self.valid or self.index >= len(self.frames):
            return ()
        if self.frames[self.index] != block:
            if self.index:
                self.valid = False
                self.frames = []
            return ()
        self.index += 1
        kinds = []
        if self.index == 1:
            kinds.append('start')
        if self.index == len(self.frames):
            kinds.append('end')
            self.frames = []
        out = [dict(id=self.response, kind=kind, generation=self.generation) for kind in kinds]
        self.marks.extend(out)
        return out

    def ack(self, mark):
        if self.gate is None:
            return self._ack(mark)
        with self.gate[0].lock:
            return self._ack(mark)

    def _ack(self, mark):
        if (not self.valid or self.acks >= len(self.marks) or type(mark) is not dict
                or type(mark.get('generation')) is not int or mark != self.marks[self.acks]):
            return False
        kind = ('playback_started', 'playback_done')[self.acks]
        def confirm():
            return self.dialogue.playback(kind,self.question,self.response,generation=self.generation)
        if self.gate:
            if not self.gate[0].receipt(self.gate[1],kind,apply=confirm):
                return False
        elif not confirm():
            return False
        self.acks += 1
        return True
