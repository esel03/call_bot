FROM alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
ARG APP_UID=10001
ARG APP_GID=10001
RUN apk add --no-cache asterisk python3 \
    && addgroup -g "$APP_GID" agrobot \
    && adduser -D -H -u "$APP_UID" -G agrobot agrobot \
    && adduser -D -H -u 10002 -G agrobot localpbx \
    && mkdir -p /run/agrobot-handsets /opt/pbx /etc/agrobot-sip \
    && chown localpbx:agrobot /run/agrobot-handsets \
    && chmod 2750 /run/agrobot-handsets \
    && for m in res_audiosocket app_audiosocket func_timeout pbx_config res_timing_timerfd res_clioriginate bridge_simple codec_ulaw codec_alaw; do \
         test -f "/usr/lib/asterisk/modules/$m.so" || exit 1; done
COPY --chmod=0644 containers/pbx/etc/*.conf /etc/agrobot-sip/
# Asterisk expects these files even with all external channel drivers disabled.
RUN for name in features acl udptl stasis; do printf '; Defaults only\n' > "/etc/agrobot-sip/$name.conf"; done \
    && printf '[general]\n' > /etc/agrobot-sip/indications.conf \
    && printf '[general]\ncc_max_requests=20\n' > /etc/agrobot-sip/ccss.conf
COPY --chmod=0644 телефон-тест/extensions.conf /etc/agrobot-sip/
COPY --chmod=0644 телефон-тест/bridge.py containers/isolated.py containers/pbx/supervisor.py containers/pbx/probe.py /opt/pbx/
RUN echo '6dfcbafa672baf45d89a10b063a22ec157e266e1691013368a40f0ac6d068650  /opt/pbx/bridge.py' | sha256sum -c - \
    && echo 'b4f26f06d1ce5f595e4e0be90806064e823aba4d0612205cd5ab5bf3d0f93423  /etc/agrobot-sip/extensions.conf' | sha256sum -c - \
    && python3 -IB -c 'import pathlib; [compile(p.read_bytes(), str(p), "exec") for p in pathlib.Path("/opt/pbx").glob("*.py")]'
USER localpbx:agrobot
WORKDIR /opt/pbx
HEALTHCHECK --interval=10s --timeout=6s --start-period=15s --retries=3 CMD ["python3","-IB","/opt/pbx/supervisor.py","check"]
ENTRYPOINT ["python3","-IB","-u","/opt/pbx/supervisor.py"]
