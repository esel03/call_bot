"""Reproduce the 4B phone overlay from cloud/studio/serve.py inside a build layer."""
from pathlib import Path


def assemble():
    root = Path("/opt/agrobot/agrobot")
    if Path.cwd() != root.parent or Path(__file__).resolve().parents[2] != root.parent:
        raise RuntimeError("Run only in the Docker build stage")
    changes = {}

    def replace(name, before, after):
        path = root / name
        source = changes.get(path, path.read_text(encoding="utf-8"))
        if source.count(before) != 1:
            raise RuntimeError("Review Studio overlay for changed source: " + name)
        changes[path] = source.replace(before, after)

    prompt = "def _prompt(request, *, compact=False):"
    replace("qwen.py", prompt, prompt + """
    if request.get("_phone_turn") is True:
        from .phone_chat import dialogue_prompt
        return dialogue_prompt(request)""")
    replace("qwen_schedule.py", "SLOTS = 12", "SLOTS = 3")
    replace("api_studio.py",
            "model.synthesize_wav(text, target, syn_config=SynthesisConfig(\n"
            "                        noise_scale=0.0, noise_w_scale=0.0, sentence_silence=0.20))",
            "from .phone_pronunciation import speak_wav\n    speak_wav(model, text, target, profile)")
    prices = "api_studio_prices.py"
    replace(prices, "from threading import RLock",
            "from threading import RLock\nfrom .phone_rephrase import price_readback")
    replace(prices, "def voice(self, service, cid, price_approval, request_id, studio_session=None):",
            "def voice(self, service, cid, price_approval, request_id, studio_session=None, *, repeat=0):")
    replace(prices, "text=answer['text'], campaign_id=cid",
            "text=price_readback(answer, data, repeat), campaign_id=cid")
    replace("web.py", "    return app\n",
            "    from .handsets import install as install_phones\n"
            "    install_phones(app,service,studio)\n    return app\n")
    replace("handsets.py", "if ws.headers.getlist('origin') != ['http://127.0.0.1:8765']:",
            "if (ws.headers.getlist('origin') != ['http://127.0.0.1:8765'] or "
            "ws.headers.getlist('host') != ['127.0.0.1:8765'] or ws.url.query):")
    for path, source in changes.items():
        compile(source, str(path), "exec")
    for path, source in changes.items():
        path.write_text(source, encoding="utf-8")


if __name__ == "__main__":
    assemble()
