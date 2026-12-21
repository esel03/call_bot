# Local call fixture

This configuration expects Asterisk 22.12 with `chan_websocket` and PJSIP installed under `/opt/call-bot-pbx`. ARI listens on `127.0.0.1:8088`, outbound PJSIP uses `127.0.0.1:5060`, and the local fixture endpoint listens on `127.0.0.1:5062`. The dedicated media client connects to `ws://127.0.0.1:9001/media` in the integrated host-network runtime. Use plain-text chan_websocket control messages.

Set an ARI password in a private host-only `ari.conf` derived from `ari.conf.example`. Set the corresponding `CALL_BOT_ARI_USER` and `CALL_BOT_ARI_PASSWORD` in the application's environment. Never commit the actual password. The `callbot-pbx` service user must own the prefix `var` paths. Place a recording of the local test phrase in `var/lib/asterisk/sounds/en/callbot/refusal.sln16`, 16 kHz, mono signed 16-bit little-endian PCM. This is the fixture for an explicit do-not-call request, separate from the production contact list.

The dialer profile uses ARI app `call-bot`, trunk `callbot-stand`, DID `+12025550101`, and its host allow-list must contain only `+12025550199,+12025550198`. The former answers and plays the refusal recording after a three second pause, the latter returns busy. No external dialplan is configured.

Use the Asterisk CLI `http show status`, `pjsip show endpoints`, and `module show like chan_websocket` to verify the isolated host. In the unified UI create/publish the campaign, import local fixture recipients, start the queue, and verify attempts, recordings and resulting independent axes. A healthy PBX or mock transport test alone does not establish a successful integrated call.
