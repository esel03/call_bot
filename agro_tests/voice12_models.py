"""Общие реальные веса и ограничитель памяти только для изолированных испытаний."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
from threading import Event, Thread
from time import monotonic_ns

from agrobot.line_session_policy import LinePolicy
from agrobot.local_dialogue import LocalLLM
from agrobot.qwen import load_qwen
from agrobot.voice_experiment_models import piper_tts


def gpu_free():
    result=subprocess.check_output(['nvidia-smi','--query-gpu=memory.free,utilization.gpu',
                          '--format=csv,noheader,nounits'],text=True,timeout=4)
    return list(map(int,result.strip().split(',')))


@contextmanager
def resource_guard(layers, *, single_line=False):
    if layers==0:
        yield
        return
    from agrobot.qwen_schedule import SLOTS,CONTEXT,BATCH
    compact = single_line and layers==32 and (SLOTS,CONTEXT,BATCH)==(1,1536,64)
    if not compact and (not 0<layers<=23 or (SLOTS,CONTEXT,BATCH)!=(1,2048,128)):
        raise ValueError('Ожидается изолированный однопоточный профиль контекста')
    free,load=gpu_free()
    if free<(5680 if compact else 5500) or load>5:
        raise RuntimeError('GPU занят')
    stop=Event()
    minimum=[free]
    def monitor():
        try:
            while not stop.wait(.15):
                minimum[0]=min(minimum[0],gpu_free()[0])
                if minimum[0]<1090:
                    os._exit(79)
        except Exception:
            os._exit(80)
    worker=Thread(target=monitor,daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(5)
        print(json.dumps(dict(gpu_min_free_mib=minimum[0])), flush=True)


class Models:
    def __init__(self,options):
        from faster_whisper import WhisperModel
        self.options = options
        started = monotonic_ns()
        use_cuda = bool(options.gpu_layers)
        # Один исполнитель только для отдельной, обеспеченной запасом, линии.
        compact = options.gpu_layers==32
        if compact and (options.channel!='engine' or options.load!=1):
            raise ValueError('Компактный профиль разрешён только на одной линии движка')
        workers = 1 if compact else 2
        self.whisper = WhisperModel(os.environ['DUAL_ASR'],device='cuda' if use_cuda else 'cpu',
                                    compute_type='int8_float16' if use_cuda else 'int8',cpu_threads=2,num_workers=workers,
                                    local_files_only=True)
        if compact and gpu_free()[0] < 3965:
            raise RuntimeError('После загрузки Whisper недостаточный запас для 32 слоёв')
        self.llm = LocalLLM(load_qwen(os.environ['DUAL_QWEN'],gpu_layers=options.gpu_layers))
        if not use_cuda:
            self.llm.backend._llama._ctx.set_n_threads(3,3)
        self.piper = piper_tts(os.environ['DUAL_VOICE'])
        llm,tts = self.llm.capabilities(),self.piper.capabilities()
        self.policy = LinePolicy('Дмитрий','faster-whisper-prefix',llm['model'],llm['version'],
                                 tts['model'],tts['version'],8000)
        self.environment = dict(policy=asdict(self.policy),gpu_layers=options.gpu_layers,
                                asr=Path(os.environ['DUAL_ASR']).name,asr_workers=workers,
                                compute_type=self.whisper.model.compute_type,
                                rate=16000,receiver_rate=8000,model='WhisperPrefixes')
        print(json.dumps(dict(load_ms=round((monotonic_ns()-started)/1e6),environment=self.environment),
                         ensure_ascii=False),flush=True)

@contextmanager
def studio(options):
    """На выходе LocalStudio с разделяемыми весами. Не создаёт HTTP-сервер или рабочую БД."""
    from agrobot.api_studio import LocalStudio
    with resource_guard(options.gpu_layers):
        models = Models(options)
        try:
            target = LocalStudio(voices={'Дмитрий': Path(os.environ['DUAL_VOICE'])})
            target._llm = models.llm
            target._recognition.put((0, models.whisper))
            target._workers = 1
            if hasattr(target, 'enable_prefix'):
                target.enable_prefix(models.whisper)
            target.environment = dict(models.environment, model='LocalStudio', rate=8000)
            yield target
        finally:
            models.llm.backend._llama.close()
