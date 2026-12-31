from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .handy import StrokeRange


def ordered(bounds: tuple[int, int]) -> tuple[int, int]:
    if bounds[0] > bounds[1]:
        raise ValueError("Минимум должен быть не больше максимума")
    return bounds


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)


Count = Annotated[int, Field(strict=True, ge=0, le=999)]
Seconds = Annotated[int, Field(strict=True, ge=0, le=86400)]
PositiveSeconds = Annotated[int, Field(strict=True, ge=1, le=86400)]
Minutes = Annotated[int, Field(strict=True, ge=1, le=1440)]
Percent = Annotated[int, Field(strict=True, ge=0, le=100)]
CountRange = Annotated[tuple[Count, Count], AfterValidator(ordered)]
TimeRange = Annotated[tuple[Seconds, Seconds], AfterValidator(ordered)]
PositiveRange = Annotated[tuple[PositiveSeconds, PositiveSeconds], AfterValidator(ordered)]
Bpm = Annotated[int, Field(strict=True, ge=1, le=480)]
BpmRange = Annotated[tuple[Bpm, Bpm], AfterValidator(ordered)]
TemporaryPattern = Literal["three", "four", "three_two", "descending", "double", "triple", "relaxed", "acceleration",
                           "tempo", "random", "teasing", "cluster", "red_green", "custom"]
Pattern = Literal["steady", TemporaryPattern]
TEMPORARY_PATTERNS = frozenset(get_args(TemporaryPattern))
DEFAULT_PATTERN_SECONDS = (6, 12)
EventType = Literal["edge", "ruin", "full"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Few = Annotated[int, Field(strict=True, ge=1, le=10)]
Short = Annotated[int, Field(strict=True, ge=1, le=60)]
FewRange = Annotated[tuple[Few, Few], AfterValidator(ordered)]
ShortRange = Annotated[tuple[Short, Short], AfterValidator(ordered)]


class Event(Model):
    enabled: bool = True
    count: CountRange = (1, 1)
    rest: TimeRange = (30, 60)
    gap: TimeRange = (60, 120)


class Edge(Event):
    count: CountRange = (1, 3)
    rest: TimeRange = (8, 12)
    gap: TimeRange = (30, 40)
    countdown: TimeRange = (5, 10)
    auto_confirm: bool = True
    phase: TimeRange = (5, 15)


class Finale(Model):
    full: Percent = 80
    ruin: Percent = 20
    denial: Percent = 0


class Penalty(Model):
    mode: Literal["stop", "continue"] = "stop"
    seconds: Seconds = 60
    patterns: CountRange = (1, 3)
    probability: Percent = 0
    bonus: set[EventType] = Field(default_factory=set)


class Media(Model):
    sources: list[Name] = Field(default_factory=list, max_length=200)
    formats: set[Literal["photo", "gif", "video"]] = {"photo", "gif", "video"}
    photo_seconds: PositiveSeconds = 5
    gif_mode: Literal["auto", "fixed"] = "auto"
    gif_min_seconds: PositiveSeconds = 10
    gif_seconds: PositiveSeconds = 10
    video_mode: Literal["full", "limited"] = "full"
    video_seconds: PositiveSeconds = 15
    video_limit: PositiveSeconds = 240


class CustomRhythm(Model):
    name: Name
    beats: Annotated[str, StringConstraints(pattern=r"^[01]*1[01]*$", max_length=48)]


class Lube(Model):
    enabled: bool = False
    weight: Percent = 20
    gap: PositiveSeconds = 60


class Stroking(Model):
    weights: dict[TemporaryPattern, Percent] = Field(default_factory=dict)
    tempo_deviation: Percent = 50
    cluster_sets: FewRange = (3, 6)
    cluster_reps: ShortRange = (3, 15)
    light_cycles: FewRange = (3, 7)
    green_seconds: ShortRange = (3, 15)
    red_seconds: ShortRange = (3, 15)
    custom: list[CustomRhythm] = Field(default_factory=list, max_length=20)
    lube: Lube = Field(default_factory=Lube)


class Preset(Model):
    name: Name = "Новый генератор"
    description: str = Field(default="", max_length=500)
    hide_event_counts: bool = False
    duration: Annotated[tuple[Minutes, Minutes], AfterValidator(ordered)] = (12, 18)
    interval: PositiveRange = (8, 15)
    tempo_percent: Annotated[int, Field(strict=True, ge=1, le=100)] = 75
    warmup_enabled: bool = True
    warmup_seconds: PositiveSeconds = 30
    standard_bpm: BpmRange = (30, 45)
    patterns: set[Pattern] = {"steady", "three", "double"}
    pattern_seconds: dict[TemporaryPattern, PositiveRange] = Field(
        default_factory=lambda: dict.fromkeys(sorted(TEMPORARY_PATTERNS), DEFAULT_PATTERN_SECONDS))
    stroking: Stroking = Field(default_factory=Stroking)
    edge: Edge = Field(default_factory=Edge)
    ruin: Event = Field(default_factory=lambda: Event(count=(0, 2)))
    full: Event = Field(default_factory=Event)
    denial_enabled: bool = False
    final: Finale = Field(default_factory=Finale)
    penalty: Penalty = Field(default_factory=Penalty)
    media: Media = Field(default_factory=Media)

    @model_validator(mode="after")
    def playable(self):
        if "custom" in self.patterns and not self.stroking.custom:
            raise ValueError("Добавьте хотя бы один пользовательский рисунок")
        if self.warmup_enabled and self.warmup_seconds >= self.duration[0] * 60:
            raise ValueError("Разминка должна быть короче минимальной длительности сессии")
        weights = self.final.model_dump()
        if sum(weights.values()) != 100:
            raise ValueError("Сумма шансов финала должна быть 100%")
        for key in ("ruin", "full"):
            event = getattr(self, key)
            if weights[key] and (not event.enabled or event.count[1] == 0):
                raise ValueError("Финал требует включённого типа и количества больше нуля")
        if self.final.denial and not self.denial_enabled:
            raise ValueError("Для финала Denial включите этот исход")
        if self.penalty.mode == "continue" and self.penalty.probability and not self.penalty.bonus:
            raise ValueError("Выберите тип бонусного события или задайте вероятность 0%")
        return self


class RepostTarget(Model):
    account: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,18}$")]
    peer: Annotated[str, StringConstraints(pattern=r"^-[1-9][0-9]{0,18}$")]
    title: str = ""


class SettingsInput(Model):
    max_bpm: Bpm = 160
    metronome_volume: Annotated[int, Field(strict=True, ge=0, le=100)] = 65
    media_volume: Annotated[int, Field(strict=True, ge=0, le=100)] = 70
    media_cache_mib: Annotated[int, Field(strict=True, ge=16, le=16384)] = 512
    media_file_limit_mib: Annotated[int, Field(strict=True, ge=1, le=16384)] = 1024
    telegram_repost: RepostTarget | None = None


class Settings(SettingsInput):
    handy_stroke: StrokeRange = Field(default_factory=StrokeRange)
    civet_recording: bool = True
