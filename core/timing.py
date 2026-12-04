"""Action-specific timing; measured samples are data, never a claim of human behavior."""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Existing capture observations report ignored throws below about 1.2 s.
# Keep a margin even when browser confirmations return immediately.
CAPTURE_MIN_INTERVAL_S = 1.3


class ActionKind(StrEnum):
    NEW_TARGET = "new_target"
    REPEAT = "repeat"
    RESULT = "result"
    MENU = "menu"
    RECOVERY = "recovery"


class PointerSample(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    distance_px: float = Field(0, ge=0, le=100000)
    movement_ms: float = Field(0, ge=0, le=10000)
    hold_ms: float = Field(0, ge=0, le=2000)
    # Fractions of the target's padding box; never sample outside its hit area.
    x: float = Field(0.5, ge=0.1, le=0.9)
    y: float = Field(0.5, ge=0.1, le=0.9)


class TimingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    model: Literal["none", "uniform", "empirical"] = "empirical"
    seed: int | None = None
    # Uncalibrated starter values in milliseconds, not measured human samples.
    samples: dict[ActionKind, list[float]] = Field(default_factory=lambda: {
        ActionKind.NEW_TARGET: [350], ActionKind.REPEAT: [150],
        ActionKind.RESULT: [500], ActionKind.MENU: [250], ActionKind.RECOVERY: [1000],
    })
    pointer_samples: list[PointerSample] = Field(default_factory=list)
    burst_size: int = Field(0, ge=0, le=1000)
    pause_samples: list[float] = Field(default_factory=list)

    @field_validator("samples")
    @classmethod
    def valid_samples(cls, value):
        if set(value) != set(ActionKind):
            raise ValueError("provide samples for all five action types")
        for samples in value.values():
            cls.valid_pauses(samples)
            if not samples:
                raise ValueError("each action type needs at least one sample")
        return value

    @field_validator("pause_samples")
    @classmethod
    def valid_pauses(cls, value):
        if len(value) > 10000 or any(not math.isfinite(x) or not 0 <= x <= 30000 for x in value):
            raise ValueError("samples must be finite milliseconds in [0, 30000], at most 10000")
        return value


class AccessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["protocol", "timed_protocol", "browser"] = "protocol"
    timing: TimingConfig = Field(default_factory=TimingConfig)
    hidden_tab: Literal["pause", "continue"] = "pause"
    ready_timeout_ms: int = Field(4000, ge=50, le=30000)
    outcome_timeout_ms: int = Field(8000, ge=50, le=30000)
    max_ready_attempts: int = Field(2, ge=1, le=3)
    record_behavior: bool = False


@dataclass(frozen=True)
class TimingContext:
    repeated: bool = False
    failures: int = 0
    actions_in_burst: int = 0


class TimingPolicy:
    def __init__(self, config: TimingConfig):
        self.config = config
        self.rng = random.Random(config.seed)

    def delay_ms(self, kind: ActionKind, context: TimingContext = TimingContext()) -> float:
        cfg = self.config
        if cfg.model == "none":
            return 0.0
        if cfg.model == "uniform":
            return self.rng.uniform(100, 500)
        if kind == ActionKind.NEW_TARGET and context.repeated:
            kind = ActionKind.REPEAT
        delay = self.rng.choice(cfg.samples[kind])
        if kind == ActionKind.RECOVERY:
            delay = min(30000, delay * 2 ** min(context.failures, 10))
        elif cfg.burst_size and cfg.pause_samples and context.actions_in_burst >= cfg.burst_size:
            delay += self.rng.choice(cfg.pause_samples)
        return min(delay, 30000)

    def pointer(self, distance_px: float) -> PointerSample:
        samples = self.config.pointer_samples
        if not samples or self.config.model == "none":
            return PointerSample()
        # Keep movement/hold/offset observations together. No invented cursor wiggles.
        nearest = sorted(samples, key=lambda s: abs(s.distance_px - distance_px))[:5]
        return self.rng.choice(nearest)
