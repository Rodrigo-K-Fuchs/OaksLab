"""Medição real por (hunt, pokemon ativo): abates, XP, ouro, poções e desmaios por hora.

É o que corrige a estimativa do simulador: depois de ~10 min numa hunt, o ranking passa a
usar o número medido. Fica salvo em data/measure/<conta>.json para valer entre sessões.
Se o pokemon subir 5 níveis ou mais, a medição antiga daquele par é descartada.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from core.state import GameState
from game.combat import xp_per_kill

log = logging.getLogger(__name__)

MAX_GAP_S = 60.0          # sem notícia do jogo por mais que isso: não conta o tempo
LEVEL_RESET = 5           # o pokemon subiu isso: a medição antiga não vale mais
FULL_TRUST_S = 600.0      # 10 min medidos = confia 100% na medição
MIN_TRUST_S = 60.0        # menos que isso não entra no ranking


@dataclass
class Sample:
    seconds: float = 0.0
    kills: int = 0
    xp_trainer: int = 0
    xp_pokemon: int = 0
    gold: int = 0
    potions: int = 0
    potion_gold: int = 0
    faints: int = 0
    level: int = 0          # nível do pokemon quando a medição começou

    def per_hour(self, v: float) -> float:
        return v * 3600.0 / self.seconds if self.seconds > 0 else 0.0

    @property
    def trust(self) -> float:
        if self.seconds < MIN_TRUST_S:
            return 0.0
        return min(1.0, self.seconds / FULL_TRUST_S)

    def rates(self) -> dict[str, float]:
        return {
            "kills_h": self.per_hour(self.kills),
            "xp_trainer_h": self.per_hour(self.xp_trainer),
            "xp_pokemon_h": self.per_hour(self.xp_pokemon),
            "gold_h": self.per_hour(self.gold),
            "potion_gold_h": self.per_hour(self.potion_gold),
            "faints_h": self.per_hour(self.faints),
        }


def key(slug: str, pokemon_id) -> str:
    return f"{slug}|{pokemon_id}"


class HuntMeter:
    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.monotonic,
                 price_of: Callable[[int], int] | None = None) -> None:
        self.path = path
        self.clock = clock
        self.price_of = price_of or (lambda _id: 0)
        self.samples: dict[str, Sample] = {}
        self._key: str | None = None
        self._last: float | None = None
        self._hunt_level = 0
        self._reward: dict | None = None
        self._dirty = False
        self._saved_at = clock()
        self.load()

    # ---- leitura ----
    def get(self, slug: str, pokemon_id, *, level: int | None = None) -> Sample | None:
        sample = self.samples.get(key(slug, pokemon_id))
        # Revisited hunts are not the only ones that age: every comparison must
        # reject old-level measurements before they can override a current sim.
        if sample and level is not None and abs(level - sample.level) >= LEVEL_RESET:
            return None
        return sample

    def reward_multipliers(self, pokemon_id) -> tuple[float, float] | None:
        row = self._reward
        if (row and row["pokemon_id"] == pokemon_id
                and 0 <= self.clock() - row["at"] <= 120):
            return row["trainer_multiplier"], row["pokemon_multiplier"]
        return None

    def reward_snapshot(self) -> dict:
        row = self._reward
        if not row or self.reward_multipliers(row["pokemon_id"]) is None:
            return {"available": False}
        return {"available": True, **{k: v for k, v in row.items() if k != "at"},
                "age_seconds": round(max(0, self.clock() - row["at"]), 1)}

    # ---- entrada ----
    def pause(self) -> None:
        """Conta fora do ar: o tempo até a próxima observação não entra em nenhuma hunt."""
        self._key = None
        self._last = None
        self._hunt_level = 0
        self._reward = None

    def observe(self, state: GameState) -> None:
        """A cada estado do jogo: soma o tempo ao par (hunt, ativo) em que a conta estava."""
        now = self.clock()
        if self._key and self._last is not None:
            dt = now - self._last
            if 0 < dt <= MAX_GAP_S:
                self.samples[self._key].seconds += dt
                self._dirty = True
        self._last = now
        slug = state.hunt_slug
        active = state.active_pokemon
        if not slug or state.in_center or not active or (state.eu.get("safari") or {}).get("dentro"):
            self._key = None
            return
        self._hunt_level = int(state.hunt_level(slug) or 0)
        k = key(slug, active.get("id"))
        level = int(active.get("level") or 0)
        s = self.samples.get(k)
        if s is None or abs(level - s.level) >= LEVEL_RESET:
            s = self.samples[k] = Sample(level=level)
        self._key = k

    def on_battle_events(self, events: list[dict]) -> None:
        if not self._key:
            return
        s = self.samples[self._key]
        for e in events or []:
            k = e.get("k")
            if k == "morte":
                quem = e.get("quem")
                if quem == "selvagem" and not e.get("safari"):
                    s.kills += 1
                    s.xp_trainer += _num(e.get("xpTreinador", e.get("xp")))
                    s.xp_pokemon += _num(e.get("xpPokemon", e.get("xp")))
                    s.gold += _num(e.get("ouro"))
                    trainer = _num(e.get("xpTreinador", e.get("xp")))
                    pokemon = _num(e.get("xpPokemon", e.get("xp")))
                    if self._hunt_level > 0 and trainer > 0 and pokemon > 0:
                        slug, pid = self._key.rsplit("|", 1)
                        base = xp_per_kill(self._hunt_level)
                        self._reward = {"at": self.clock(), "source_hunt": slug,
                            "hunt_level": self._hunt_level, "pokemon_id": int(pid),
                            "base_xp_per_kill": base, "trainer_xp_per_kill": trainer,
                            "pokemon_xp_per_kill": pokemon, "trainer_multiplier": trainer / base,
                            "pokemon_multiplier": pokemon / base}
                elif quem == "jogador":
                    s.faints += 1
            elif k == "cura" and e.get("itemId") is not None:
                s.potions += 1
                s.potion_gold += int(self.price_of(int(e["itemId"])) or 0)
            else:
                continue
            self._dirty = True

    # ---- disco ----
    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.samples = {k: Sample(**v) for k, v in (raw.get("samples") or {}).items()}
        except Exception as exc:
            log.warning("medição ilegível %s: %s", self.path, exc)

    def save(self, force: bool = False) -> None:
        if not self.path or not self._dirty:
            return
        now = self.clock()
        if not force and now - self._saved_at < 60:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"samples": {k: asdict(v) for k, v in self.samples.items()}}), encoding="utf-8")
            tmp.replace(self.path)
            self._dirty = False
            self._saved_at = now
        except OSError as exc:
            log.warning("não salvou a medição: %s", exc)


def _num(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0
