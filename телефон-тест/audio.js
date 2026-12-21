// A single foreground line owns the speaker and microphone. On a change of
// line, throw away playback AND the partial microphone packet before reusing them.
class HandsetAudio extends AudioWorkletProcessor {
  constructor() {
    super();
    this.epoch = 0;
    this.ratio = 8000 / sampleRate;
    this.rx = new Float32Array(160 * 10);
    this.reset();
    this.port.onmessage = ({ data }) => {
      if (data.stop) {
        this.done = true;
      } else if (data.reset) {
        this.epoch = data.epoch;
        this.reset(data.keepPlayback);
        if (!data.keepPlayback && !this.size && !this.playing && !this.proof)
          this.port.postMessage({ empty: true, epoch: this.epoch, resetId: data.resetId });
      } else if (data.epoch === this.epoch && data.marker) {
        const { id, kind, generation } = data.marker;
        if (kind === 'start') this.proof = { id, generation, count: this.size, started: false };
        if (kind === 'end' && this.proof?.id === id && this.proof.generation === generation) this.proof.end = this.size;
      } else if (data.epoch === this.epoch && data.pcm?.byteLength === 320) {
        this.enqueue(new DataView(data.pcm));
      }
    };
  }
  reset(keepPlayback = false) {
    if (!keepPlayback) {
      this.proof = null;
      this.read = this.size = this.fraction = 0;
      this.playing = false;
    }
    this.packet = new DataView(new ArrayBuffer(320));
    this.pos = this.square = this.sum = this.weight = 0;
  }
  enqueue(frame) {
    // Limit jitter buffering. Never replay a long backlog on a mobile wake-up.
    if (this.size + 160 > this.rx.length) {
      this.proof = null; // Dropped samples cannot count as a complete question.
      this.read = (this.read + this.size - 320) % this.rx.length;
      this.size = 320;
    }
    let at = (this.read + this.size) % this.rx.length;
    for (let i = 0; i < 160; i++) {
      this.rx[at] = frame.getInt16(i * 2, true) / 32768;
      at = (at + 1) % this.rx.length;
    }
    this.size += 160;
    if (this.size >= 320) this.playing = true;
  }
  process(inputs, outputs) {
    if (this.done) return false;
    const input = inputs[0][0];
    const out = outputs[0][0];
    for (let i = 0; i < out.length; i++) {
      if (this.playing) {
        const a = this.rx[this.read];
        const b = this.size > 1 ? this.rx[(this.read + 1) % this.rx.length] : a;
        out[i] = a + (b - a) * this.fraction;
        this.fraction += this.ratio;
        if (this.fraction >= 1) {
          this.fraction -= 1;
          this.read = (this.read + 1) % this.rx.length;
          if (this.proof) {
            const p = this.proof;
            if (--p.count <= 0 && !p.started) {
              p.started = true;
              this.port.postMessage({ epoch: this.epoch, marker: { id: p.id, generation: p.generation, kind: 'start' } });
            }
            if (p.end !== undefined && --p.end <= 0) {
              this.port.postMessage({ epoch: this.epoch, marker: { id: p.id, generation: p.generation, kind: 'end' } });
              this.proof = null;
            }
          }
          if (!--this.size) this.playing = false;
        }
      } else out[i] = 0;

      // Weighted average over one 8 kHz interval, also for 44.1 kHz hardware.
      const sample = input ? input[i] : 0;
      const used = Math.min(1 - this.weight, this.ratio);
      this.sum += sample * used;
      this.weight += used;
      if (this.weight >= 1 - 1e-10) {
        const s = Math.min(1, Math.max(-1, this.sum));
        this.square += s * s;
        this.packet.setInt16(this.pos * 2, Math.round(s * 32767), true);
        this.weight = Math.max(0, this.ratio - used);
        this.sum = sample * this.weight;
        if (++this.pos === 160) {
          const pcm = this.packet.buffer;
          const level = Math.min(100, Math.round(Math.sqrt(this.square / 160) * 400));
          this.port.postMessage({ epoch: this.epoch, pcm, level }, [pcm]);
          this.packet = new DataView(new ArrayBuffer(320));
          this.pos = this.square = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor('handset-audio', HandsetAudio);
