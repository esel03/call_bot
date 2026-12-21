ARG PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254
FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HOME=/tmp
WORKDIR /opt/agrobot
RUN install -d -o 10001 -g 10001 -m 0700 /state /ipc
COPY containers/relay.py containers/relay.py

FROM base AS gateway
RUN chmod -R a+rX containers
USER 10001:10001
ENTRYPOINT ["python","-IB","containers/relay.py"]

FROM base AS runtime
COPY agrobot/release_contract.py /opt/contract/
COPY requirements.txt ./
RUN python -IB -c "import runpy; print(runpy.run_path('/opt/contract/release_contract.py')['LOCK'],end='')" > /opt/web.lock \
    && python -m pip install --no-cache-dir --only-binary=:all: -r /opt/web.lock -r requirements.txt \
    && python -m pip check
COPY LICENSE ./
COPY licenses/ licenses/
COPY agrobot/ agrobot/
COPY containers/start.py containers/isolated.py containers/state.py containers/
COPY containers/tests/smoke.py /opt/tests/smoke.py
RUN chmod -R a+rX /opt/agrobot /opt/tests
ENTRYPOINT ["python","-B","-m","containers.start"]

FROM runtime AS voice-code
COPY containers/voice/*.py containers/voice/models.sha256 containers/voice/
COPY cloud/studio/phone_*.py agrobot/
COPY телефон-тест/app.py agrobot/handsets.py
COPY телефон-тест/index.html телефон-тест/phone.css телефон-тест/phone.js телефон-тест/audio.js agrobot/handset/
RUN python -IB containers/voice/assemble.py \
    && chmod -R a+rX agrobot containers \
    && python -B -m unittest -v containers.voice.test_models

FROM voice-code AS phone-test
COPY containers/tests/phone.py containers/tests/phone.py
RUN chmod -R a+rX containers/tests && python -m pip install --no-cache-dir --only-binary=:all: numpy==2.4.6
USER 10001:10001
ENTRYPOINT ["python","-B","-m","containers.tests.phone"]

FROM voice-code AS voice
ARG TARGETARCH
RUN test "$TARGETARCH" = amd64 \
    && apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 libstdc++6 tzdata
COPY cloud/infra/cuda-requirements.txt cloud/infra/
COPY containers/voice/requirements.txt containers/voice/
ENV AGROBOT_RUNTIME=voice OMP_NUM_THREADS=6 OPENBLAS_NUM_THREADS=1 CUDA_VISIBLE_DEVICES=0 \
    XDG_CACHE_HOME=/tmp/cache XDG_RUNTIME_DIR=/tmp \
    LD_LIBRARY_PATH=/usr/local/lib/python3.11/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.11/site-packages/nvidia/cudnn/lib:/usr/local/lib/python3.11/site-packages/nvidia/cuda_runtime/lib:/usr/local/lib/python3.11/site-packages/nvidia/cuda_nvrtc/lib:/usr/local/lib/python3.11/site-packages/llama_cpp/lib
RUN python -m pip install --no-cache-dir --only-binary=:all: -r containers/voice/requirements.txt \
    && python -m pip check
USER 10001:10001
RUN python -B -c "from piper_tts import PiperVoice; from piper_tts.config import SynthesisConfig; from agrobot.handsets import install; from agrobot.phone_stream import Listening; Listening()"

FROM runtime AS web
USER 10001:10001
