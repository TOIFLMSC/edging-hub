from typing import Annotated

from fastapi import APIRouter, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from .telegram import TelegramError


class TelegramRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                # Pydantic's default errors can include the submitted credentials.
                raise HTTPException(422, "Проверьте поля запроса Telegram.") from None
            except TelegramError as exc:
                headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
                raise HTTPException(exc.status, str(exc), headers=headers) from None
            response.headers["Cache-Control"] = "no-store"
            return response
        return handle


class Application(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_id: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
    api_hash: Annotated[str, Field(pattern=r"^[A-Fa-f0-9]{32}$")]


class Login(Application):
    phone: Annotated[str, Field(min_length=1, max_length=64)]


class QRLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app: Application | None = None


class Code(BaseModel):
    code: Annotated[str, Field(min_length=1, max_length=256)]


class Password(BaseModel):
    password: Annotated[str, Field(min_length=1, max_length=1024)]


def telegram_router(telegram):
    router = APIRouter(prefix="/api/telegram", route_class=TelegramRoute)

    @router.get("/status")
    async def status():
        return await telegram.status()

    @router.get("/sources")
    async def sources(account: str | None = None):
        return await telegram.sources(expected_account=account)

    @router.get('/sources/cached')
    async def cached_sources():
        snapshot = telegram.catalog()
        return JSONResponse(snapshot if snapshot is not None else {'account': telegram.linked_account()},
                            headers={'Cache-Control': 'no-store'})

    @router.get("/sources/page")
    async def source_page(account: str, cursor: str | None = None, folders: bool = False):
        return await telegram.source_page(account, cursor, folders=folders)

    @router.get("/avatar/{peer}")
    async def avatar(peer: int, account: str):
        contents = await telegram.avatar(str(peer), expected_account=account)
        if not contents:
            raise HTTPException(404, "У источника нет фотографии.")
        return Response(contents, media_type="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})

    @router.post("/login/start")
    async def start(login: Login):
        return await telegram.start(login.api_id, login.api_hash, login.phone)

    @router.post("/login/qr")
    async def qr(login: QRLogin):
        return await telegram.qr(login.app)

    @router.post("/login/qr/poll")
    async def poll_qr():
        return await telegram.poll_qr()

    @router.post("/login/resend")
    async def resend():
        return await telegram.resend()

    @router.post("/login/code")
    async def code(login: Code):
        return await telegram.code(login.code)

    @router.post("/login/password")
    async def password(login: Password):
        return await telegram.password(login.password)

    @router.post("/logout")
    async def logout():
        return await telegram.logout()

    return router
