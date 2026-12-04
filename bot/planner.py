"""Ranking de hunts para a conta: para cada hunt liberada, o melhor pokemon do time e quanto rende.

Estimativa do simulador (game/combat.py) misturada com a medição real (bot/meter.py):
com 10 min medidos vale só o medido. Regras de sempre:
- hunt liberada: nível do treinador ≥ nível da hunt
- pokemon utilizável: inicial, ou nível ≤ treinador + 5 (/shared/pokemon-nivel-treinador.mjs)
- margem de nível: hunt ≤ nível do pokemon + margem (+ bônus quando a vantagem de tipo é ×2,5+)
- sobrevivência: golpe/luta do selvagem dentro da margem (combat.SimResult.survives)
- desmaio medido acima do tolerado descarta a hunt para aquele pokemon
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from bot.meter import HuntMeter
from core.config import ModeConfig
from core.state import GameState
from game import combat
from game.species import SPECIES_DB, SpeciesDB

TRAINER_LEVEL_SLACK = 5     # pokemon até treinador + 5
STRONG_TYPE = 2.5           # vantagem de tipo que libera níveis extras
MAX_SIMULATED_HUNTS = 120   # hunts simuladas por rodada (as de nível mais alto + as fixas)

METRIC_LABELS = {
    "xp": "XP do treinador/h",
    "xp_pokemon": "XP do pokemon/h",
    "gold": "ouro líquido/h",
}


@dataclass
class Choice:
    slug: str
    name: str
    level: int
    area: str
    types: tuple[str, ...]
    species: list[int]
    pokemon_id: int | None = None
    pokemon_name: str = ""
    pokemon_level: int = 0
    kills_h: float = 0.0
    xp_h: float = 0.0
    xp_pokemon_h: float = 0.0
    gold_h: float = 0.0
    potion_h: float = 0.0
    net_gold_h: float = 0.0
    hit_frac: float = 0.0
    fight_frac: float = 0.0
    one_shot: bool = False
    viable: bool = False
    reason: str = ""
    trust: float = 0.0          # parte medida (0 = só estimativa, 1 = só medição)
    measured_min: float = 0.0
    score: float = 0.0
    simulated_kills_h: float = 0.0
    measured_kills_h: float | None = None
    sample_level: int | None = None
    trainer_xp_multiplier: float = 1.0
    pokemon_xp_multiplier: float = 1.0
    rewards_calibrated: bool = False

    def metric(self, metric: str) -> float:
        if metric == "gold":
            return self.net_gold_h
        if metric == "xp_pokemon":
            return self.xp_pokemon_h
        return self.xp_h

    def as_row(self) -> dict:
        return {
            "slug": self.slug, "name": self.name, "level": self.level, "area": self.area,
            "types": list(self.types), "pokemon": self.pokemon_name, "pokemon_id": self.pokemon_id,
            "pokemon_level": self.pokemon_level, "kills_h": round(self.kills_h),
            "xp_h": round(self.xp_h), "gold_h": round(self.gold_h), "potion_h": round(self.potion_h),
            "xp_pokemon_h": round(self.xp_pokemon_h), "score": round(self.score),
            "net_gold_h": round(self.net_gold_h), "viable": self.viable, "reason": self.reason,
            "trust": round(self.trust, 2), "measured_min": round(self.measured_min, 1),
            "hit_frac": round(self.hit_frac, 3), "fight_frac": round(self.fight_frac, 3),
            "basis": "measured" if self.trust == 1 else "blended" if self.trust else "simulated",
            "sample_level": self.sample_level, "simulated_kills_h": round(self.simulated_kills_h),
            "measured_kills_h": round(self.measured_kills_h) if self.measured_kills_h is not None else None,
            "trainer_xp_multiplier": round(self.trainer_xp_multiplier, 4),
            "pokemon_xp_multiplier": round(self.pokemon_xp_multiplier, 4),
            "rewards_calibrated": self.rewards_calibrated, "one_shot": self.one_shot,
        }


def can_use_pokemon(p: dict, trainer_level: int) -> bool:
    """podeUsarPokemon: o inicial sempre; os outros até treinador + 5."""
    return bool(p.get("starter")) or int(p.get("level") or 1) <= int(trainer_level or 1) + TRAINER_LEVEL_SLACK


def hunt_unlocked(hunt: dict, trainer_level: int) -> bool:
    """liberada(h) do cliente: nível do treinador ≥ nível da hunt."""
    return int(trainer_level or 0) >= int(hunt.get("nivel") or 0)


def level_allowed(hunt_level: int, pk_level: int, best_ef: float, mode: ModeConfig) -> bool:
    limit = pk_level + mode.level_margin
    if best_ef >= STRONG_TYPE:
        limit += mode.strong_type_bonus
    return hunt_level <= limit


def potions_available(state: GameState) -> bool:
    """A poção automática do jogo está ligada e há alguma das poções escolhidas no inventário."""
    auto = state.automation
    if not auto.get("autoPotion"):
        return False
    items = state.items
    return any(items.get(int(i), 0) > 0 for i in auto.get("potionIds") or [])


def seasonal_type(state: GameState) -> str | None:
    """Tipo do Dia Sazonal, a menos que a conta tenha o escudo de novato."""
    ds = state.eu.get("diaSazonal") or {}
    tipo = ds.get("tipo")
    if not tipo:
        return None
    mediana = (state.eu.get("loja") or {}).get("medianaServidor")
    try:
        if mediana and float(mediana) > 1 and float(state.level or 1) < float(mediana):
            return None
    except (TypeError, ValueError):
        pass
    return str(tipo)


class Planner:
    def __init__(self, db: SpeciesDB | None = None) -> None:
        self.db = db or SPECIES_DB
        self._sims: dict[tuple, combat.SimResult] = {}

    def rank(self, state: GameState, mode: ModeConfig, meter: HuntMeter | None = None,
             metric: str = "xp", include: set[str] | None = None,
             pokemon_ids: set[int] | None = None) -> list[Choice]:
        """Hunts ordenadas da melhor para a pior pela `metric` (xp | xp_pokemon | gold).

        `include`: slugs que entram mesmo fora do corte (hunt atual, hunt fixa).
        `pokemon_ids`: restringe os pokemon considerados (ex.: só o que está upando).
        """
        if not self.db.loaded:
            return []
        include = include or set()
        trainer = int(state.level or 1)
        cat = state.catalogs
        table = cat.get("tabelaTipos") or {}
        amp = float(cat.get("ampliacaoHunt") or combat.AMPLIFICATION)
        hp_mult = float(cat.get("multHpSelvagem") or combat.WILD_HP_MULT)
        dmg_mult = float(cat.get("multDanoSelvagem") or combat.WILD_DMG_MULT)
        season = seasonal_type(state)
        potions = potions_available(state)
        margin = mode.survival_margin

        team = [p for p in state.team if can_use_pokemon(p, trainer)]
        if pokemon_ids is not None:
            team = [p for p in team if p.get("id") in pokemon_ids]
        if not team:
            return []
        fighters = {p["id"]: (p, combat.our_fighter(p, self.db.get(p.get("speciesId")))) for p in team}

        # hunts candidatas
        hunts = []
        for h in state.hunts:
            lvl = int(h.get("nivel") or 0)
            slug = h.get("slug")
            if not slug or not hunt_unlocked(h, trainer):
                continue
            if slug not in include:
                if mode.areas and h.get("area") not in mode.areas:
                    continue
                if mode.min_level and lvl < mode.min_level:
                    continue
                if mode.max_level and lvl > mode.max_level:
                    continue
            especies = [(self.db.get(e.get("pokeId")), int(e.get("pontos") or 1)) for e in h.get("especies") or []]
            if not especies or any(sp is None for sp, _ in especies):
                continue
            hunts.append((h, especies))
        top_level = max((p["level"] for p in team), default=1) + mode.level_margin + mode.strong_type_bonus
        hunts = [x for x in hunts if int(x[0].get("nivel") or 0) <= top_level or x[0]["slug"] in include]
        hunts.sort(key=lambda x: -int(x[0].get("nivel") or 0))
        keep = hunts[:MAX_SIMULATED_HUNTS] + [x for x in hunts[MAX_SIMULATED_HUNTS:] if x[0]["slug"] in include]

        out: list[Choice] = []
        for h, especies in keep:
            lvl = int(h.get("nivel") or 1)
            main = max(especies, key=lambda x: x[1])[0]
            wilds = [(combat.wild_fighter(sp, lvl, hp_mult, dmg_mult), pts) for sp, pts in especies]
            lineup = combat.wave_lineup(wilds, combat.wave_size(h))
            base = Choice(slug=h["slug"], name=h.get("nome") or h["slug"], level=lvl, area=h.get("area") or "",
                          types=main.types, species=[sp.id for sp, _ in especies])
            best: Choice | None = None
            for pid, (p, fighter) in fighters.items():
                best_ef = min(combat.best_effectiveness(fighter, w, table, amp) for w, _ in wilds)
                if not level_allowed(lvl, fighter.level, best_ef, mode):
                    continue
                c = self._evaluate(base, h, p, fighter, lineup, table, amp, season, potions, margin, meter, mode)
                c.score = c.metric(metric)
                if best is None or (c.viable, c.score) > (best.viable, best.score):
                    best = c
            if best is not None:
                out.append(best)
        out.sort(key=lambda c: (not c.viable, -c.score))
        return out

    def _evaluate(self, base: Choice, h: dict, p: dict, fighter: combat.Fighter, lineup, table, amp,
                  season, potions: bool, margin: float, meter: HuntMeter | None, mode: ModeConfig) -> Choice:
        lvl = base.level
        k = (h["slug"], p["id"], fighter.level, fighter.max_hp, season, amp,
             tuple(sorted((fighter.stats or {}).items())))
        sim = self._sims.get(k)
        if sim is None:
            sim = combat.simulate(fighter, lineup, table, amp, season=season)
            if len(self._sims) > 20000:
                self._sims.clear()
            self._sims[k] = sim
        xp_kill = combat.xp_per_kill(lvl)
        gold_kill = combat.gold_per_kill(lvl)
        kills = sim.kills_h
        multipliers = meter.reward_multipliers(p["id"]) if meter else None
        trainer_mult, pokemon_mult = multipliers or (1.0, 1.0)
        xp = kills * xp_kill * trainer_mult
        gold = kills * gold_kill
        potion = kills * sim.dmg_per_kill * combat.GOLD_PER_HP if potions else 0.0
        c = Choice(**{**base.__dict__})
        c.pokemon_id = p["id"]
        c.pokemon_name = fighter.name
        c.pokemon_level = fighter.level
        c.simulated_kills_h = sim.kills_h
        c.trainer_xp_multiplier, c.pokemon_xp_multiplier = trainer_mult, pokemon_mult
        c.rewards_calibrated = multipliers is not None
        c.hit_frac = sim.worst_hit_frac
        c.fight_frac = sim.worst_fight_frac
        c.one_shot = sim.one_shot
        c.viable = sim.survives(margin, potions)
        c.reason = "" if c.viable else sim.risk_text(margin, potions)
        xp_p = kills * xp_kill * pokemon_mult
        sample = meter.get(h["slug"], p["id"], level=fighter.level) if meter else None
        if sample and sample.trust > 0:
            w = sample.trust
            r = sample.rates()
            kills = (1 - w) * kills + w * r["kills_h"]
            # Compare all hunts under the currently observed XP multipliers.
            # Older buffs must not make a measured hunt beat every unvisited one.
            measured_xp = r["kills_h"] * xp_kill * trainer_mult if multipliers else r["xp_trainer_h"]
            measured_xp_p = r["kills_h"] * xp_kill * pokemon_mult if multipliers else r["xp_pokemon_h"]
            xp = (1 - w) * xp + w * measured_xp
            xp_p = (1 - w) * xp_p + w * measured_xp_p
            gold = (1 - w) * gold + w * r["gold_h"]
            potion = (1 - w) * potion + w * r["potion_gold_h"]
            c.trust = w
            c.measured_min = sample.seconds / 60
            c.sample_level = sample.level
            c.measured_kills_h = r["kills_h"]
            if sample.faints and r["faints_h"] > mode.max_faints_h:
                c.viable = False
                c.reason = f"desmaiou aqui ({sample.faints}× em {sample.seconds / 60:.0f} min medidos)"
        c.kills_h = kills
        c.xp_h = xp
        c.xp_pokemon_h = xp_p
        c.gold_h = gold
        c.potion_h = potion
        c.net_gold_h = gold - potion
        return c

    def best_pokemon_for(self, state: GameState, slug: str, mode: ModeConfig, meter: HuntMeter | None,
                         metric: str, pokemon_ids: set[int] | None = None) -> Choice | None:
        ranked = self.rank(state, mode, meter, metric, include={slug}, pokemon_ids=pokemon_ids)
        return next((c for c in ranked if c.slug == slug), None)


def fmt_rate(v: float) -> str:
    if not math.isfinite(v):
        return "—"
    v = round(v)
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:.1f} mi".replace(".", ",")
    if abs(v) >= 10_000:
        return f"{v / 1000:.0f} mil"
    return f"{v:,}".replace(",", ".")
