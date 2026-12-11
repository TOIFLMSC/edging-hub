import re
from urllib.parse import urlsplit

from fastapi.responses import PlainTextResponse
from starlette.datastructures import Headers


LOOPBACK = re.compile(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?", re.IGNORECASE)
DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def public_https_origin(value):
    if value is None:
        return None
    parts = urlsplit(value)
    host = parts.hostname or ""
    port = parts.port
    authority = host if port in (None, 443) else f"{host}:{port}"
    if not DNS_NAME.fullmatch(host) or port == 0 or value != "https://" + authority:
        raise ValueError("Укажите один HTTPS-origin без пути, например https://hub.example.org")
    return value


class WebOrigin:
    def __init__(self, app, public_origin=None):
        self.app = app
        self.public_origin = public_origin

    @staticmethod
    def origin(scope, public_origin):
        scheme = scope.get("scheme", "http")
        scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
        host = Headers(scope=scope).get("host", "")
        origin = f"{scheme}://{host}"
        if (scheme in {"http", "https"} and LOOPBACK.fullmatch(host)) or origin == public_origin:
            return origin
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] in {"http", "websocket"}:
            origin = self.origin(scope, self.public_origin)
            if scope["type"] == "websocket":
                if origin is None or Headers(scope=scope).get("origin") != origin:
                    await send({"type": "websocket.close", "code": 1008})
                    return
            elif origin is None:
                await PlainTextResponse("Invalid host header or scheme", status_code=400)(scope, receive, send)
                return
        await self.app(scope, receive, send)
