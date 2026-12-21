#!/usr/bin/env bash
# Launch call_bot alongside an existing Wiki model deployment without touching it.
set -euo pipefail
cd "$(dirname "$0")/.."
STATE_DIR=${CALL_BOT_STATE_DIR:-/opt/call_bot-state}
IMAGE=${CALL_BOT_IMAGE:-call-bot-web:integration}
container=call-bot-web
llm_container=${CALL_BOT_LLM_CONTAINER:-wiki-voice-llm-1}
stt_container=${CALL_BOT_STT_CONTAINER:-wiki-voice-stt-1}
llm=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$llm_container")
[[ -n "$llm" ]]
stt_provider=${CALL_BOT_STT_PROVIDER:-qwen}
if [[ -z "${CALL_BOT_STT_PROVIDER:-}" && -f "$STATE_DIR/speechkit-stt.env" ]] && grep -Fxq 'STT_PROVIDER=speechkit' "$STATE_DIR/speechkit-stt.env"; then
  stt_provider=speechkit
fi
stt_args=(-e "STT_PROVIDER=$stt_provider")
if [[ "$stt_provider" == qwen ]]; then
  stt=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$stt_container")
  [[ -n "$stt" ]]
  stt_args+=(-e "STT_API_URL=http://$stt:8001/v1")
elif [[ "$stt_provider" != speechkit ]]; then
  echo "Invalid CALL_BOT_STT_PROVIDER" >&2; exit 1
fi
mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"
args=(--network host --restart unless-stopped --name "$container"
  -v "$STATE_DIR:/state" --env-file config/dialogue.env --env-file config/vad.env
  --env-file config/tts.env --env-file config/llm.env --env-file config/stt.env
  -e "LLM_API_URL=http://$llm:8080/v1"
  -e CALL_BOT_DB=/state/live.sqlite -e CALL_BOT_TEST_DB=/state/browser-tests.sqlite)
for file in "$STATE_DIR/speechkit.env" "$STATE_DIR/speechkit-stt.env" "$STATE_DIR/deepseek.env" "$STATE_DIR/runtime.env" "$STATE_DIR/pbx.env"; do
  if [[ -f "$file" ]]; then args+=(--env-file "$file"); fi
done
args+=("${stt_args[@]}")
# runtime.env selects observation/live, and holds the admin credentials.
# Neither the existing Wiki containers nor their Git checkout is changed.
if docker container inspect "$container" >/dev/null 2>&1; then
  docker rm -f "$container" >/dev/null
fi
docker run -d "${args[@]}" "$IMAGE" uvicorn app.main:app --host 127.0.0.1 --port 8002 --no-proxy-headers --ws-max-size 2000000
