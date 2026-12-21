#!/usr/bin/env bash
# Test-only management instance. It cannot admit or dial a real contact.
set -euo pipefail
cd "$(dirname "$0")/.."
TEST_STATE=${CALL_BOT_ACCEPTANCE_STATE:-/opt/call-bot-zero-state}
CREDENTIALS_DIR=${CALL_BOT_STATE_DIR:-/opt/call_bot-state}
IMAGE=${CALL_BOT_IMAGE:-call-bot-web:integration}
container=call-bot-zero-test
[[ "$(realpath -m "$TEST_STATE")" != "$(realpath -m "$CREDENTIALS_DIR")" ]]
install -d -m 700 "$TEST_STATE"
llm=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' wiki-voice-llm-1)
[[ -n "$llm" ]]
stt_provider=${CALL_BOT_STT_PROVIDER:-qwen}
stt_env=()
if [[ -f "$CREDENTIALS_DIR/speechkit-stt.env" ]]; then
  stt_env=(--env-file "$CREDENTIALS_DIR/speechkit-stt.env")
  if [[ -z "${CALL_BOT_STT_PROVIDER:-}" ]] && grep -Fxq 'STT_PROVIDER=speechkit' "$CREDENTIALS_DIR/speechkit-stt.env"; then
    stt_provider=speechkit
  fi
fi
stt_args=(-e "STT_PROVIDER=$stt_provider")
if [[ "$stt_provider" == qwen ]]; then
  stt=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' wiki-voice-stt-1)
  [[ -n "$stt" ]]
  stt_args+=(-e "STT_API_URL=http://$stt:8001/v1")
elif [[ "$stt_provider" != speechkit ]]; then
  echo "Invalid CALL_BOT_STT_PROVIDER" >&2; exit 1
fi
umask 077
if [[ ! -f "$TEST_STATE/test.env" ]]; then
  { printf '%s\n' CALL_BOT_ADMIN_USER=acceptance CALL_BOT_MODE=observation CALL_BOT_SEED_AGRO=false
    printf 'CALL_BOT_ADMIN_PASSWORD='; openssl rand -hex 18
    printf '%s\n' 'CALL_BOT_MOCK_RESPONSES={"reserve":{"outcome":"succeeded","delay_ms":1500}}'
  } > "$TEST_STATE/test.env"
fi
# Deliberately never import live runtime.env or pbx.env, and force observation.
if docker container inspect "$container" >/dev/null 2>&1; then
  docker rm -f "$container" >/dev/null
fi
docker run -d --rm --name "$container" --network host -v "$TEST_STATE:/test-state" \
  --env-file config/dialogue.env --env-file config/vad.env --env-file config/tts.env \
  --env-file config/llm.env --env-file config/stt.env \
  --env-file "$CREDENTIALS_DIR/speechkit.env" --env-file "$CREDENTIALS_DIR/deepseek.env" \
  "${stt_env[@]}" \
  --env-file "$TEST_STATE/test.env" -e CALL_BOT_MODE=observation -e CALL_BOT_SEED_AGRO=false \
  -e CALL_BOT_DB=/test-state/manager.sqlite -e CALL_BOT_TEST_DB=/test-state/results.sqlite \
  -e CALL_BOT_SMOKE_URL=http://127.0.0.1:8003 -e VAD_END_SILENCE_MS=480 \
  -e "LLM_API_URL=http://$llm:8080/v1" "${stt_args[@]}" \
  "$IMAGE" uvicorn app.main:app --host 127.0.0.1 --port 8003 --no-proxy-headers --ws-max-size 2000000
