"""Device-independent stroke controls and a local simulation of the metronome motion."""

from typing import Annotated, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator


Position = Annotated[int, Field(strict=True, ge=0, le=100)]


class StrokeRange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    lower: Position = 20
    upper: Position = 60

    @model_validator(mode="after")
    def check_order(self):
        if self.lower >= self.upper:
            raise ValueError("Нижняя граница должна быть меньше верхней")
        return self


class StrokeEdit(BaseModel):
    stroke: StrokeRange
    ticket: str | None = Field(default=None, max_length=100)
    game: str | None = None
    device: str | None = Field(default=None, max_length=32)
    connection: str | None = Field(default=None, max_length=64)


class SimulatedOutput(Protocol):
    """Local test output. A hardware transport will plan buffered points, not stream samples."""

    def move(self, position: float) -> None: ...

    def stop(self) -> None: ...


class HandyPlayback:
    def __init__(self, stroke: StrokeRange, output: SimulatedOutput | None = None):
        self.stroke = stroke
        self.output = output
        self.armed = False
        self.position = None
        self.last_clock = None

    @property
    def available(self):
        return self.output is not None

    def arm(self, enabled):
        self.stop()
        self.armed = enabled and self.output is not None

    def stop(self):
        self.last_clock = None
        if self.position is not None:
            self.output.stop()
            self.position = None

    def set_stroke(self, stroke):
        if stroke == self.stroke:
            return
        self.stroke = stroke
        self.last_clock = None
        if self.position is not None:
            self.move(min(stroke.upper, max(stroke.lower, self.position)))

    def move(self, position):
        if self.position != position:
            self.output.move(position)
            self.position = position

    def sync(self, frame):
        if not self.armed:
            return
        if not frame["moving"]:
            self.stop()
            return
        low, high = self.stroke.lower, self.stroke.upper
        at = frame["clock"]
        previous, self.last_clock = self.last_clock, at
        progress = 0
        ticks = frame["ticks"]
        for (_, start, hit), (_, end, _) in zip(ticks, ticks[1:]):
            if hit and previous is not None:
                if previous < (start + end) / 2 <= at:
                    self.move(high)
                if previous < end <= at:
                    self.move(low)
            if start <= at < end:
                if hit:
                    phase = (at - start) / (end - start)
                    progress = 1 - abs(1 - 2 * phase)
                break
        self.move(round(low + (high - low) * progress, 3))
