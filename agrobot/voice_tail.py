"""Conservative voice continuation detector. Never starts an utterance by itself."""


def weak_voice(pcm: bytes, rate: int = 16000) -> bool:
    """Periodic voice under the normal RMS gate, 8/16 kHz signed PCM16 mono.

    A bound of 40 ms limits per-block work. Normalized autocorrelation avoids
    mistaking low-amplitude white noise or DC for a sustained syllable.
    """
    if (rate not in (8000,16000) or type(pcm) is not bytes or len(pcm)%2
            or len(pcm)<rate//25):
        return False
    import numpy as np
    x = np.frombuffer(pcm[-(rate*2//25):], dtype='<i2').astype(np.float64)
    x -= x.mean()
    n = len(x)
    energy = float(x @ x)
    if energy < n*28**2:
        return False
    # Voiced speech: one pitch period between 80 and 360 Hz. Require
    # substantial overlap and energy in both halves of the comparison.
    a,b = rate//360, min(rate//80, n*2//3)
    auto = np.correlate(x,x,mode='full')[n-1+a:n+b]
    power = np.cumsum(x*x)
    left = power[n-1-b:n-a][::-1]
    right = energy - power[a-1:b]
    return bool(np.any((left > energy*.12) & (right > energy*.12)
                       & (auto > .60*np.sqrt(np.maximum(0.,left*right)))))
