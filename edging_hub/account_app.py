"""Authenticate requests before selecting an isolated Edging Hub profile."""

import asyncio
import os
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import Annotated

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.requests import HTTPConnection

from .account_handy import AccountHandy
from .accounts import Account, Accounts, SESSION_SECONDS
from .civet.browser import BrowserTransport
from .app import WebFiles, create_app
from .handy_cloud import CloudHandy
from .store import Store
from .telegram import Telegram
from .web_origin import WebOrigin, public_https_origin


COOKIE = "edging_hub_session"
ACCOUNT_PROTOCOL = "edging-hub."
Username = Annotated[str, StringConstraints(min_length=1, max_length=50)]
Password = Annotated[str, StringConstraints(min_length=1, max_length=128)]
NewPassword = Annotated[str, StringConstraints(min_length=12, max_length=128)]


class UserInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: Username


class Login(UserInput):
    password: Password


class Activate(UserInput):
    code: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    password: NewPassword


class ChangePassword(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current: Password
    password: NewPassword


class Runtimes:
    def __init__(self, accounts, build):
        self.accounts = accounts
        self.build = build
        self.apps = {}
        self.lock = asyncio.Lock()
        self.stack = None

    @asynccontextmanager
    async def serve(self):
        async with AsyncExitStack() as stack:
            self.stack = stack
            try:
                for account in self.accounts.users():
                    if account.enabled and account.profile_ready:
                        await self.get(account)
                yield
            finally:
                self.stack = None
                self.apps.clear()

    async def get(self, account):
        async with self.lock:
            if account.id not in self.apps:
                directory = self.accounts.profile_path(account)
                database = directory / "hub.sqlite3"
                if self.stack is None or not account.profile_ready:
                    raise HTTPException(503, "Профиль недоступен")
                try:
                    Store.verify_profile(database, recover=True)
                except ValueError as error:
                    raise HTTPException(503, str(error)) from None
                runtime = self.build(account, database)
                await self.stack.enter_async_context(runtime.router.lifespan_context(runtime))
                self.apps[account.id] = runtime
            return self.apps[account.id]

    def any_game(self):
        return any(app.state.live.active() for app in self.apps.values())

    def revoke(self, account):
        runtime = self.apps.get(account.id)
        if runtime is not None:
            runtime.state.live.revoke()


class Attempts:
    def __init__(self):
        self.recent = deque()
        self.hashing = asyncio.Semaphore(1)

    async def check(self, operation, *args):
        now = monotonic()
        while self.recent and now - self.recent[0] >= 60:
            self.recent.popleft()
        if len(self.recent) >= 16:
            raise HTTPException(429, "Слишком много попыток. Попробуйте позже",
                                headers={"Retry-After": str(max(1, int(61 - (now - self.recent[0]))))})
        self.recent.append(now)
        async with self.hashing:
            return await asyncio.to_thread(operation, *args)


def create_account_app(accounts: Accounts, *, installation_key=None, cloud_factory=CloudHandy,
                       profile_factory=None, public_origin=None, civet_transport=None):
    public_origin = public_https_origin(public_origin)
    if profile_factory is None:
        installation = AccountHandy(accounts, installation_key)

        def profile_factory(account, path):
            return create_app(path, deployment_root=accounts.directory, handy_cloud=cloud_factory(),
                              telegram=Telegram(path.parent, keep_application=account.owner),
                              handy_keys=installation.for_account(account.id), public_origin=public_origin,
                              civet_transport=(civet_transport or BrowserTransport()) if account.owner else None)

    runtimes = Runtimes(accounts, profile_factory)
    files = WebFiles(directory=Path(__file__).with_name("web"), html=True)
    attempts = Attempts()

    def cookie_name(request):
        return f"{COOKIE}_{request.url.port or (443 if request.url.scheme in {'https', 'wss'} else 80)}"

    def token(request):
        return request.cookies.get(cookie_name(request))

    def identity(request: HTTPConnection) -> Account | None:
        account = accounts.session(token(request))
        expected = request.headers.get("x-edging-hub-account")
        return account if expected is None or (account is not None and account.username == expected) else None

    def required(request, *, admin=False):
        user = identity(request)
        if user is None:
            raise HTTPException(401, "Выполните вход")
        if admin and not user.owner:
            raise HTTPException(403, "Нужна учётная запись администратора")
        return user

    def signed_in(request, result):
        if result is None:
            raise HTTPException(401, "Проверьте логин, пароль или код")
        account, issued = result
        accounts.logout(token(request))
        response = JSONResponse(account.view())
        response.set_cookie(cookie_name(request), issued, max_age=SESSION_SECONDS, httponly=True,
                            secure=request.url.scheme == "https", samesite="strict")
        return response

    @asynccontextmanager
    async def lifespan(_app):
        async with runtimes.serve():
            yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(WebOrigin, public_origin=public_origin)

    @app.middleware("http")
    async def guard(request, call_next):
        if request.method not in {"GET", "HEAD"}:
            origin = WebOrigin.origin(request.scope, public_origin)
            if origin is None or request.headers.get("origin") != origin:
                return JSONResponse({"detail": "Недопустимый источник команды"}, 403)
            if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                return JSONResponse({"detail": "Требуется JSON"}, 415)
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, error):
        return JSONResponse({"detail": "Проверьте заполненные поля"}, 422)

    @app.get("/api/health")
    async def health():
        return {"service": "edging_hub", "stage": 4, "status": "ok", "revision": os.getenv("PULL_CD_REVISION"),
                "account_mode": "managed",
                "active_game": runtimes.any_game()}

    @app.get("/api/auth/me")
    async def me(request: Request):
        account = identity(request)
        return {"account": account.view() if account else None, "setup_required": accounts.owner_pending()}

    @app.post("/api/auth/login")
    async def login(request: Request, data: Login):
        return signed_in(request, await attempts.check(accounts.login, data.username, data.password))

    @app.post("/api/auth/activate")
    async def activate(request: Request, data: Activate):
        return signed_in(request, await attempts.check(accounts.activate, data.username, data.code, data.password))

    @app.post("/api/auth/logout")
    async def logout(request: Request):
        if request.headers.get("x-edging-hub-account") and identity(request) is None:
            raise HTTPException(401, "Сеанс уже завершён или изменён")
        accounts.logout(token(request))
        response = JSONResponse({"ok": True})
        response.delete_cookie(cookie_name(request), httponly=True,
                               secure=request.url.scheme == "https", samesite="strict")
        return response

    @app.post("/api/auth/password")
    async def change_password(request: Request, data: ChangePassword):
        account = required(request)
        return signed_in(request, await attempts.check(accounts.change_password, account, token(request),
                                                        data.current, data.password))

    @app.get("/api/auth/users")
    async def users(request: Request):
        required(request, admin=True)
        return [account.view() for account in accounts.users()]

    @app.post("/api/auth/users", status_code=201)
    async def add(request: Request, data: UserInput):
        required(request, admin=True)
        try:
            account, code = accounts.add(data.username)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return {"account": account.view(), "code": code}

    @app.post("/api/auth/users/{user}/reset")
    async def reset(request: Request, user: str):
        required(request, admin=True)
        try:
            return {"code": accounts.reset(user)}
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @app.post("/api/auth/users/{user}/{action}")
    async def enable(request: Request, user: str, action: str):
        required(request, admin=True)
        if action not in {"enable", "disable"}:
            raise HTTPException(404)
        try:
            target = accounts.user(user)
            accounts.set_enabled(user, action == "enable")
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        if action == "disable":
            runtimes.revoke(target)
        return {"ok": True}

    async def dispatch(scope, receive, send):
        path = scope["path"]
        if scope["type"] == "http" and not path.startswith("/api/"):
            await files(scope, receive, send)
            return
        if scope["type"] == "websocket" and path not in {"/api/live/ws", "/api/civet/ws"}:
            await send({"type": "websocket.close", "code": 1008})
            return
        request = HTTPConnection(scope)
        user = identity(request)
        protocol = ACCOUNT_PROTOCOL + user.username if user else None
        if user is None or (scope["type"] == "websocket" and protocol not in scope.get("subprotocols", ())):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await JSONResponse({"detail": "Выполните вход"}, 401)(scope, receive, send)
            return
        if scope["type"] == "websocket" and path == "/api/civet/ws" and not user.owner:
            await send({"type": "websocket.close", "code": 1008})
            return
        profile = await runtimes.get(user)
        child = dict(scope, account_protocol=protocol, auth_active=lambda: identity(request) == user)
        await profile(child, receive, send)

    app.mount("/", dispatch)
    return app
