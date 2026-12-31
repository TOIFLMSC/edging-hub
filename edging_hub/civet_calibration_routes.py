from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .civet.calibration import CompareRequest, ProfileDraft, reference
from .civet.detectors import SECOND
from .handy_cloud import HandyCloudError
from .live import InputClock


class Access(BaseModel):
    ticket: str | None = Field(default=None, max_length=100)


class Marker(Access):
    kind: Literal["rest","short","long","movement","motion_stop","motion_resume"]
    input_clock: InputClock | None = None
    game: str | None = Field(default=None, max_length=100)


class NewProfile(Access):
    draft: ProfileDraft
    use_reference: bool = False


class ApplyProfile(Access):
    profile_id: UUID
    audit_id: UUID | None = None
    live: bool = False
    game: UUID | None = None


class ResetZero(Access):
    probe_disconnected: bool
    output_stopped: bool


def calibration_router(capture, live, allow_device_change, read_log):
    routes = APIRouter(prefix="/calibration")
    stream, log, calibration = capture.stream, capture.log, capture.calibration

    def reference_window():
        if stream.status()["state"] != "streaming":
            raise HTTPException(409,"Дождитесь свежего потока Civet")
        samples = [row for row in capture.reference_samples if row["quality"] == "fresh"]
        if len(samples) < 150 or samples[-1]["received_ns"] - samples[0]["received_ns"] < 20*SECOND:
            raise HTTPException(409,"Нужно не менее 20 секунд свежего сигнала в покое")
        cutoff = samples[-1]["received_ns"] - 25*SECOND
        return reference([row for row in samples if row["received_ns"] >= cutoff])

    @routes.post("/zero")
    async def zero(action: ResetZero):
        def require_quiet():
            allow_device_change(action.ticket)
            if live.active() or live.handy.armed:
                raise HTTPException(409,"Завершите сессию и дождитесь остановки Handy")
            if live.handy_cloud is not None:
                try:
                    live.handy_cloud.require_quiet()
                except HandyCloudError as exc:
                    raise HTTPException(409,str(exc)) from exc

        require_quiet()
        if capture.zeroing:
            raise HTTPException(409,"Сброс нуля уже выполняется")
        before = stream.status()["sample"]
        capture.zeroing = True
        try:
            await stream.reset_baseline(confirmed=True, output_stopped=action.output_stopped,
                                        probe_disconnected=action.probe_disconnected, guard=require_quiet)
        except (ValueError,OSError) as exc:
            raise HTTPException(409,str(exc)) from exc
        finally:
            capture.zeroing = False
        return {"before":before,"status":"waiting"}

    @routes.get("/reference")
    async def current_reference():
        if live.active():
            raise HTTPException(409,"Рабочий фон записывается перед сессией")
        return reference_window()

    @routes.post("/marker")
    async def marker(action: Marker):
        allow_device_change(action.ticket)
        if not capture.run or capture.run.mode != "service" or not capture.enabled:
            raise HTTPException(409,"Начните сервисную сессию с записью Civet")
        if action.game is not None and action.game != capture.run.game_id:
            raise HTTPException(409, "Сессия сменилась")
        # Motion controls are annotations only, not evidence for an automation audit.
        control = action.kind in {"motion_stop", "motion_resume"}
        row = {"kind": "motion_marker" if control else "calibration_marker",
               "received_ns": stream.clock(), "class": action.kind,
               "input_clock": action.input_clock.model_dump() if action.input_clock else None}
        if log.error or not capture.append(row):
            raise HTTPException(503, "Метка не сохранена. Проверьте запись Civet")
        return {"marked":action.kind}

    @routes.get("/profiles")
    async def profiles():
        active = {key:item["id"] for key,item in calibration.active.items()}
        return {"profiles":await read_log(calibration.list_profiles),"active":active}

    @routes.post("/profiles")
    async def save_profile(action: NewProfile):
        allow_device_change(action.ticket)
        if capture.device is None:
            raise HTTPException(409,"Подключите выбранный Civet")
        draft = action.draft
        quality = None
        if action.use_reference:
            if live.active():
                raise HTTPException(409,"Фон выбирается перед сессией")
            quality = reference_window()
            try:
                p = type(draft.parameters).model_validate(
                    draft.parameters.model_dump() | {k:quality[k] for k in ("baseline_kpa","noise_kpa")}
                )
            except ValueError as exc:
                raise HTTPException(409,"Сигнал покоя слишком шумный для профиля Civet") from exc
            draft = draft.model_copy(update={"parameters":p})
        return await read_log(calibration.save,draft,device=capture.device,source=stream.transport.source,
                              sample_quality=quality)

    @routes.post("/compare")
    async def compare(action: CompareRequest):
        try:
            return await read_log(calibration.audit,action)
        except (KeyError,ValueError) as exc:
            raise HTTPException(422,str(exc)) from exc

    @routes.post("/apply")
    async def apply(action: ApplyProfile):
        allow_device_change(action.ticket)
        try:
            if action.live:
                if action.audit_id is not None:
                    raise ValueError("Проверенный допуск применяется со следующей сессии")
                profile = await read_log(calibration.profile,str(action.profile_id))
                if live.owner != action.ticket or not live.active() or live.game.id != str(action.game):
                    raise ValueError("Игровое окно сменилось")
                capture.change_profile(profile)
                return profile
            return await read_log(calibration.activate,str(action.profile_id),
                                  str(action.audit_id) if action.audit_id else None)
        except (ValueError,KeyError) as exc:
            raise HTTPException(422,str(exc)) from exc

    @routes.get("/sessions")
    async def calibration_sessions():
        return await read_log(log.catalog)

    @routes.get("/recommendation/{game_id}")
    async def recommendation(game_id: UUID):
        return await read_log(calibration.recommendation,str(game_id))

    @routes.get("/observe/{game_id}")
    async def observe(game_id: UUID, after: int = Query(default=0,ge=0)):
        timeline = await read_log(log.observe,str(game_id),after)
        if timeline is None:
            raise HTTPException(404,"Запись Civet не найдена")
        return timeline | {"sensor":{key:value for key,value in stream.status().items()
                                     if key in {"state","age_ms","generation","error"}}}

    return routes
