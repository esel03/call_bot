"""CPU-only route and WS checks. No microphones, inference, calls or real contacts."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time

import uvicorn
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from agrobot.web import create_app
from containers.isolated import check_network

ORIGIN = "http://127.0.0.1:8765"
WS = "ws://127.0.0.1:8765/phone-test/ws"


def get(path):
    client = http.client.HTTPConnection("127.0.0.1", 8765, timeout=4)
    try:
        client.request("GET", path)
        response = client.getresponse()
        assert response.status == 200, (path, response.status)
        return response.read()
    finally:
        client.close()


def main():
    check_network()
    with tempfile.TemporaryDirectory() as work:
        api = create_app(Path(work) / "routes.sqlite", dual_config={"mode": "LOCAL_ONLY"})
        server = uvicorn.Server(uvicorn.Config(
            api, host="127.0.0.1", port=8765, proxy_headers=False,
            access_log=False, ws="websockets-sansio", ws_max_size=2048,
            ws_max_queue=16, ws_per_message_deflate=False, log_level="error"))
        worker = threading.Thread(target=server.run, daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            caps = json.loads(get("/api/tree"))["studio"]
            assert caps["browser_phone"] and not caps["dial"] and not caps["operations"]
            assert get("/phone-test/") and get("/phone-test/audio.js")
            try:
                with connect(WS, origin="http://127.0.0.1:9999", proxy=None, open_timeout=3):
                    raise AssertionError("Unexpected origin accepted")
            except InvalidStatus as exc:
                assert exc.response.status_code == 403
            with connect(WS, origin=ORIGIN, proxy=None, open_timeout=3) as client:
                client.send(json.dumps({"op": "register", "number": "+12025550103"}))
                msg = json.loads(client.recv(timeout=4))
                assert msg["state"] == "error" and "не найден" in msg["reason"]
        finally:
            server.should_exit = True
            worker.join(6)
            assert not worker.is_alive()
    print("PASS phone UI, WS handshake, refused foreign origin and unimported number")


if __name__ == "__main__":
    main()
