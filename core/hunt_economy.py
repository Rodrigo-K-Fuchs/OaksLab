"""Confirmed per-hunt economics, separated by active Pokémon and input policy.

Old combat-meter files have no complete supply costs and are intentionally not
imported. Rates only use observed online time; a gap never becomes free farming.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
import math
from pathlib import Path
import time

from core.economy import consumed_supply, natural
from core.fileio import write_text_atomic

log = logging.getLogger(__name__)
MIN_RATE_SECONDS = 120
VERDICT_SECONDS = 600
STALE_SECONDS = 24 * 3600


@dataclass
class HuntSample:
    key: str
    slug: str
    name: str
    pokemon_id: int
    pokemon_name: str
    level: int
    capture_mode: str
    seconds: float = 0
    kills: int = 0
    gold: int = 0
    captures: int = 0
    faints: int = 0
    used: dict[str, int] = field(default_factory=dict)
    costs: dict[str, int] = field(default_factory=dict)
    unknown_costs: int = 0
    unknown_loot: int = 0
    updated_at: float = 0

    def row(self, now: float) -> dict:
        cost = sum(self.costs.values())
        net = None if self.unknown_costs or self.unknown_loot else self.gold - cost
        factor = 3600 / self.seconds if self.seconds > 0 else None
        per_h = lambda n: round(n * factor, 1) if n is not None and factor is not None else None
        balls = sum(v for k, v in self.used.items() if k.startswith('ball:'))
        ball_cost = sum(v for k, v in self.costs.items() if k.startswith('ball:'))
        stale = now - self.updated_at > STALE_SECONDS
        if stale:
            verdict, label, reason = 'stale', 'Medição antiga', 'Reobserve esta hunt; os dados têm mais de 24 horas.'
        elif net is None:
            verdict, label, reason = 'unknown', 'Custo incompleto', 'Há consumo ou loot sem preço/valor conhecido.'
        elif self.seconds < MIN_RATE_SECONDS or self.kills < 5:
            verdict, label, reason = 'measuring', 'Ainda medindo', 'Aguarde pelo menos 2 min e 5 abates.'
        elif self.faints:
            verdict, label, reason = 'risk', 'Risco de desmaio', 'Houve desmaio nesta amostra; reveja o Pokémon e a cura.'
        elif net < 0:
            verdict, label, reason = 'loss', 'Não compensa', 'O loot observado não cobriu bolas, poções e revives.'
        elif self.seconds < VERDICT_SECONDS or self.kills < 20:
            verdict, label, reason = 'measuring', 'Lucro parcial', 'Resultado positivo; aguarde 10 min e 20 abates para avaliar.'
        elif net <= self.gold * 0.05:
            verdict, label, reason = 'thin', 'Margem apertada', 'Sobra no máximo 5% do loot após os consumíveis.'
        else:
            verdict, label, reason = 'worth', 'Vale a pena', 'O loot cobre os consumíveis com margem nesta amostra.'
        return {**asdict(self), 'net_gold': net, 'gold_h': per_h(self.gold),
                'cost_h': per_h(cost) if net is not None else None,
                'ball_cost_h': per_h(ball_cost), 'healing_cost_h': per_h(cost - ball_cost),
                'net_gold_h': per_h(net), 'balls_used': balls,
                'capture_rate_pct': round(100 * self.captures / balls, 1) if balls else None,
                'gold_per_capture': round(ball_cost / self.captures, 1) if self.captures and not self.unknown_costs else None,
                'verdict': verdict, 'verdict_label': label, 'reason': reason, 'stale': stale}


class HuntEconomy:
    def __init__(self, path: Path | None = None, price_of=lambda *_: None,
                 clock=time.monotonic, wall=time.time):
        self.path, self.price_of, self.clock, self.wall = path, price_of, clock, wall
        self.samples: dict[str, HuntSample] = {}
        self.current_key: str | None = None
        self.last_key: str | None = None
        self._last: float | None = None
        self._saved_at = 0.0
        self._dirty = False
        self.load()

    @staticmethod
    def context(state, cfg, *, allow_center=False):
        p, eu = state.active_pokemon, state.eu
        if (not state.welcomed or not state.hunt_slug or (state.in_center and not allow_center) or not p
                or (eu.get('safari') or {}).get('dentro') or (eu.get('boss') or {}).get('arena')
                or eu.get('mistico') or (eu.get('casa') or {}).get('dentro')):
            return None
        auto = state.automation
        server_capture = bool(auto.get('autoBallAteCapturar') or auto.get('autoBallSemParar'))
        capture_mode = 'jogo' if server_capture else 'bot' if cfg.actions_enabled and cfg.capture.enabled else 'manual/pausado'
        capture_policy = cfg.capture.model_dump() if capture_mode == 'bot' else {}
        if capture_policy and cfg.xp_spending_enabled:
            capture_policy['protect_profit'] = False
        policy = {'capture_mode': capture_mode, 'capture': capture_policy,
                  'auto': {k: auto.get(k) for k in ('autoPotion', 'potionIds', 'hpLimiar', 'autoRevive',
                            'reviveIds', 'autoBallAteCapturar', 'autoBallSemParar', 'ballIds')},
                  'season': (eu.get('diaSazonal') or {}).get('chave'), 'species': p.get('speciesId')}
        digest = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()[:16]
        return f'{state.hunt_slug}|{p.get("id")}|{digest}', capture_mode

    def tick(self):
        now = self.clock()
        if self.current_key and self._last is not None:
            delta = now - self._last
            if 0 < delta <= 60:
                sample = self.samples[self.current_key]
                sample.seconds += delta
                sample.updated_at = self.wall()
                self._dirty = True
        self._last = now if self.current_key else None

    def observe(self, state, cfg):
        self.tick()
        context = self.context(state, cfg)
        if context is None:
            self.current_key, self._last = None, None
            return
        key, mode = context
        p = state.active_pokemon
        level = int(p.get('level') or 0)
        sample = self.samples.get(key)
        if sample is None or abs(level - sample.level) >= 5 or self.wall() - sample.updated_at > STALE_SECONDS:
            sample = self.samples[key] = HuntSample(key, state.hunt_slug, state.hunt_name(state.hunt_slug) or state.hunt_slug,
                p.get('id'), p.get('nome') or str(p.get('id')), level, mode, updated_at=self.wall())
            self._dirty = True
        self.current_key = self.last_key = key
        self._last = self.clock()

    def pause(self):
        self.tick()
        self.current_key, self._last = None, None

    def on_events(self, events):
        self.tick()
        if not self.current_key:
            return
        sample = self.samples[self.current_key]
        for event in events or []:
            if not isinstance(event, dict) or event.get('safari'):
                continue
            kind = event.get('k')
            if kind == 'morte' and event.get('quem') == 'selvagem':
                sample.kills += 1
                gold = natural(event.get('ouro'))
                if gold is None:
                    sample.unknown_loot += 1
                else:
                    sample.gold += gold
            elif kind == 'morte' and event.get('quem') in ('jogador', 'treinador'):
                sample.faints += 1
            supply = consumed_supply(event)
            if supply:
                item_kind, item_id, category = supply
                key = f'{item_kind}:{item_id}'
                sample.used[key] = sample.used.get(key, 0) + 1
                price = natural(self.price_of(item_kind, item_id)) if item_id is not None else None
                if price is None:
                    sample.unknown_costs += 1
                else:
                    sample.costs[key] = sample.costs.get(key, 0) + price
                if category == 'ball' and event.get('sucesso') is True:
                    sample.captures += 1
            sample.updated_at = self.wall()
            self._dirty = True

    def supply_rates(self, state, cfg) -> dict[str, float]:
        context = self.context(state, cfg, allow_center=True)
        sample = self.samples.get(context[0]) if context else None
        if (sample is None or sample.seconds < MIN_RATE_SECONDS
                or self.wall() - sample.updated_at > STALE_SECONDS
                or abs(int(state.active_pokemon.get('level') or 0) - sample.level) >= 5):
            return {}
        return {key: value * 3600 / sample.seconds for key, value in sample.used.items()
                if value >= 3 and not key.endswith(':None')}

    def snapshot(self):
        rows = [s.row(self.wall()) for s in self.samples.values()]
        rows.sort(key=lambda r: r['updated_at'], reverse=True)
        current = next((r for r in rows if r['key'] == (self.current_key or self.last_key)), None)
        return {'current': current, 'observing': self.current_key is not None, 'profiles': rows[:80],
                'required_minutes': VERDICT_SECONDS // 60}

    def load(self):
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if data.get('version') != 1:
                return
            for row in data.get('profiles', [])[-200:]:
                sample = HuntSample(**row)
                numbers = (sample.seconds, sample.updated_at, sample.kills, sample.gold, sample.captures,
                           sample.faints, sample.unknown_costs, sample.unknown_loot, *sample.used.values(), *sample.costs.values())
                if not all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in numbers):
                    continue
                self.samples[sample.key] = sample
            if self.samples:
                self.last_key = max(self.samples.values(), key=lambda s: s.updated_at).key
        except (OSError, TypeError, ValueError) as exc:
            log.warning('medição econômica por hunt ilegível: %s', exc)

    def save(self, force=False):
        if not self.path or not self._dirty or (not force and self.clock() - self._saved_at < 30):
            return
        try:
            profiles = sorted(self.samples.values(), key=lambda s: s.updated_at)[-200:]
            write_text_atomic(self.path, json.dumps({'version': 1, 'profiles': [asdict(s) for s in profiles]}, ensure_ascii=False))
            self._dirty, self._saved_at = False, self.clock()
        except OSError as exc:
            log.warning('não salvou a economia por hunt: %s', exc)
