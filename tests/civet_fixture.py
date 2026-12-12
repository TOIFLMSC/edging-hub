import asyncio
import sys
from pathlib import Path
from time import perf_counter_ns

import uvicorn
from starlette.responses import JSONResponse
from starlette.routing import Route

from edging_hub.app import create_app
from edging_hub.civet.browser import BrowserTransport
from edging_hub.civet.transport import SimulatedTransport
from edging_hub.presets import Preset
from edging_hub.store import Store
from tests.handy_fixture import MockHandy


def main():
    path = Path(sys.argv[1]) / "hub.sqlite3"
    Store(path).save(Preset(name="Civet Test", warmup_enabled=False))
    browser = sys.argv[3:] == ["web"]
    transport = BrowserTransport() if browser else SimulatedTransport(("simulated-a", "simulated-b"))
    handy = MockHandy()
    app = create_app(path, civet_transport=transport, handy_output=handy)
    handy.expose_state(app)

    async def replay(request):
        action = (await request.json())["action"]
        link = transport.connection
        if action == "replay":
            for raw in ("0000", "e7ff", "1603", "a806", "1603"):
                link.notify(bytes.fromhex(f"d001000000000000{raw}00000000000000"))
                await asyncio.sleep(.1)
        elif action in {"refill_trigger", "refill_stable", "refill_keep_low"}:
            values = {"refill_trigger": [(200, 21), (30, 32)],
                      "refill_stable": [(120, 25)], "refill_keep_low": [(30, 22)]}[action]
            for value, count in values:
                for _ in range(count):
                    link.notify(bytes.fromhex("d001000000000000") + value.to_bytes(2, "little") + bytes(7))
                    await asyncio.sleep(.101)
        elif action == "drop":
            link.drop()
        elif action == "buffered":
            for _ in range(5):
                link.notify(bytes.fromhex("d001000000000000160300000000000000"))
        elif action in {"high","low"}:
            raw = "a806" if action == "high" else "0000"
            link.notify(bytes.fromhex(f"d001000000000000{raw}00000000000000"))
        elif action == "reference":
            capture = app.state.live.civet
            clock = capture.stream.clock
            # Advance real receipt intervals without making a browser test sleep for 25 seconds.
            end = perf_counter_ns()
            start = end-25_000_000_000
            await capture.stream.close()
            await capture.stream.scan()
            capture.stream.clock = lambda: start
            try:
                await capture.stream.connect("simulated-b")
                for i in range(251):
                    capture.stream.clock = lambda tick=i: start+tick*100_000_000
                    pressure = ("0c03", "1603", "2003")[i % 3]
                    transport.connection.notify(bytes.fromhex(f"d001000000000000{pressure}00000000000000"))
            finally:
                capture.stream.clock = clock
        return JSONResponse({"ok": True})

    if not browser:
        app.router.routes.insert(-1, Route("/fixture/civet", replay, methods=["POST"]))
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[2]))


if __name__ == "__main__":
    main()
