"""Fase 4: captura (bot/capture.py).

Eventos no formato da gravação de 02/12/2026 (Paras, Shellder), sem dados de conta.
"""
import asyncio

from bot.capture import CORPSE_S, RESULT_WAIT_S, CaptureTask, capture_ball
from bot.engine import BotEngine
from core.actions import check_allowed
from core.config import CaptureConfig, InstanceConfig, ModeConfig
from core.state import GameState

BALLS = [
    {"id": 1, "nome": "Poke Ball", "catchRate": 1, "priceGold": 5, "compravel": True},
    {"id": 2, "nome": "Great Ball", "catchRate": 2, "priceGold": 20, "compravel": True},
    {"id": 3, "nome": "Super Ball", "catchRate": 3, "priceGold": 50, "compravel": True},
    {"id": 4, "nome": "Ultra Ball", "catchRate": 4, "priceGold": 130, "compravel": True},
]
HUNTS = [
    {"slug": "paras", "nome": "Paras", "area": "kanto", "nivel": 1, "especies": [{"pokeId": 46, "nome": "Paras", "pontos": 1}]},
    {"slug": "shellder", "nome": "Shellder", "area": "kanto", "nivel": 10,
     "especies": [{"pokeId": 90, "nome": "Shellder", "pontos": 1}]},
]


def make_state(**eu) -> GameState:
    st = GameState(clock=lambda: 1796216000.0)
    estado = {"cheio": True, "nick": "t", "level": 40, "huntSlug": "paras", "balls": {"1": 34, "4": 484},
              "pokedex": {"46": {"k": 356, "c": 0}, "90": {"k": 900, "c": 3}},
              "automation": {"autoBallAteCapturar": False, "autoBallSemParar": False}, **eu}
    st.apply({"t": "welcome", "hunts": HUNTS, "catalogoBolas": BALLS, "estado": estado})
    return st


class Host:
    def __init__(self, state: GameState, cfg: InstanceConfig) -> None:
        self.state, self.cfg = state, cfg
        self.sent: list[dict] = []
        self.logs: list[str] = []

    def is_online(self) -> bool:
        return True

    async def send(self, msg: dict) -> bool:
        check_allowed(msg)
        self.sent.append(msg)
        return True

    def shop(self):
        return []

    def _log(self, text: str) -> None:
        self.logs.append(text)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def setup(capture: CaptureConfig | None = None, mode: ModeConfig | None = None, **eu):
    cfg = InstanceConfig(id="conta1", name="Conta 1",
                         capture=capture or CaptureConfig(enabled=True, ball_ids=[1, 4]),
                         mode=mode or ModeConfig())
    host = Host(make_state(**eu), cfg)
    clock = Clock()
    task = CaptureTask()
    return BotEngine(host, tasks=[task], clock=clock), host, clock, task


def spawn(slot, sp, nome):
    return {"k": "spawn", "slot": slot, "speciesId": sp, "nome": nome, "level": 1, "hp": 60, "maxHp": 60}


def death(slot, nome):
    return {"k": "morte", "quem": "selvagem", "slot": slot, "nome": nome, "xp": 9}


def tick(engine, clock, dt=3.0):
    clock.t += dt
    asyncio.run(engine.tick())


def throws(host):
    return [(m["ballId"], m["slot"]) for m in host.sent if m["t"] == "ball.throw"]


# ---------------- escolha da bola ----------------
def test_capture_ball_strong_or_cheap_from_inventory():
    inv = {1: 34, 2: 0, 4: 484}
    cfg = CaptureConfig(ball_ids=[1, 2, 4], prefer="strong")
    assert capture_ball(cfg, inv, BALLS) == 4
    assert capture_ball(cfg.model_copy(update={"prefer": "cheap"}), inv, BALLS) == 1
    assert capture_ball(cfg, {1: 3}, BALLS) == 1                 # a preferida acabou: usa a próxima
    assert capture_ball(cfg, {}, BALLS) is None
    assert capture_ball(CaptureConfig(ball_ids=[2, 4]), {2: 1, 4: 1}) == 4   # sem catálogo: ordem do id


def test_old_config_without_new_fields_still_loads():
    cfg = InstanceConfig.model_validate({"id": "c", "name": "C", "capture": {"enabled": True, "ball_ids": [1]}})
    assert cfg.capture.targets == "missing" and cfg.capture.until_count == 1 and cfg.capture.prefer == "strong"


# ---------------- só o que falta na Pokédex ----------------
def test_throws_only_at_missing_species():
    engine, host, clock, task = setup()
    engine.on_battle_events([spawn(1, 46, "Paras"), spawn(2, 90, "Shellder"), death(2, "Shellder"), death(1, "Paras")])
    tick(engine, clock)
    assert throws(host) == [(4, 1)]          # Paras tem 0 capturas; Shellder já tem 3
    assert 2 not in task.corpses and task.skipped == 1


def test_capture_holds_species_until_pokedex_updates():
    engine, host, clock, task = setup()
    engine.on_battle_events([spawn(1, 46, "Paras"), spawn(3, 46, "Paras"), death(1, "Paras")])
    tick(engine, clock)
    engine.on_battle_events([
        {"k": "bola", "ballId": 4, "slot": 1, "sucesso": True, "chance": 0.012, "shiny": False},
        {"k": "capturado", "pokemon": {"id": 1, "nome": "Paras", "speciesId": 46, "shiny": False}},
        death(3, "Paras"),
    ])
    tick(engine, clock)
    assert throws(host) == [(4, 1)]          # a Pokédex ainda diz 0, mas acabou de capturar
    assert task.caught == 1


def test_hunt_mode_keeps_throwing_until_hunt_is_done():
    mode = ModeConfig(mode="hunt", hunt_slug="paras", captures_to_finish=3)
    engine, host, clock, _ = setup(mode=mode, pokedex={"46": {"k": 1, "c": 2}})
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
    tick(engine, clock)
    assert throws(host) == [(4, 1)]          # 2 < 3 capturas para concluir


def test_species_from_name_when_spawn_was_missed():
    engine, host, clock, _ = setup()
    engine.on_battle_events([death(5, "Paras")])
    tick(engine, clock)
    assert throws(host) == [(4, 5)]


# ---------------- todo corpo (shiny) ----------------
def test_all_targets_one_ball_per_tick_cheapest_first():
    capture = CaptureConfig(enabled=True, targets="all", ball_ids=[1, 4], prefer="cheap")
    engine, host, clock, _ = setup(capture=capture)
    engine.on_battle_events([spawn(1, 46, "Paras"), spawn(2, 90, "Shellder"), death(1, "Paras"), death(2, "Shellder")])
    tick(engine, clock)
    tick(engine, clock)
    assert throws(host) == [(1, 1), (1, 2)]


# ---------------- tempo e respostas ----------------
def test_unanswered_throw_is_retried_once_then_dropped():
    engine, host, clock, task = setup()
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
    tick(engine, clock)
    tick(engine, clock, dt=RESULT_WAIT_S - 1)     # ainda esperando o `bola`
    assert len(throws(host)) == 1
    tick(engine, clock, dt=2)                     # o servidor ignorou: tenta de novo
    assert len(throws(host)) == 2
    tick(engine, clock, dt=RESULT_WAIT_S + 1)
    assert len(throws(host)) == 2 and not task.corpses


def test_old_corpses_expire():
    engine, host, clock, task = setup(balls={})   # sem bolas: o corpo fica esperando
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
    tick(engine, clock)
    assert 1 in task.corpses and "sem nenhuma" in task.status
    tick(engine, clock, dt=CORPSE_S + 1)
    assert not task.corpses


def test_hunt_change_clears_corpses():
    engine, host, clock, task = setup()
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras"), {"k": "hunt", "slug": "shellder", "nome": "Shellder"}])
    tick(engine, clock)
    assert throws(host) == [] and not task.corpses


def test_game_error_drops_corpse_with_short_wait():
    engine, host, clock, task = setup()
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
    tick(engine, clock)
    engine.on_server_error("bola.semCorpo", "Esse corpo já sumiu")
    assert not task.corpses and task.retry_at - clock.t <= 5.0


# ---------------- quando não arremessar ----------------
def test_no_throw_in_safari_or_with_game_vip_auto_ball():
    for eu in ({"safari": {"dentro": True}},
               {"automation": {"autoBallAteCapturar": True, "autoBallSemParar": False}}):
        engine, host, clock, task = setup(**eu)
        engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
        tick(engine, clock)
        assert throws(host) == [], eu
        assert task.status.startswith(("pausada", "o jogo já arremessa"))


def test_disabled_capture_does_nothing():
    engine, host, clock, task = setup(capture=CaptureConfig(enabled=False))
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
    tick(engine, clock)
    assert throws(host) == [] and task.status == "desligada"


def test_capture_counts_targets_and_unattempted_expirations_but_not_filtered_ones():
    engine, host, clock, task = setup(CaptureConfig(enabled=True, targets="species", species_ids=[46], ball_ids=[4]),
                                      balls={})
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras"), spawn(2, 90, "Shellder"), death(2, "Shellder")])
    tick(engine, clock)
    tick(engine, clock, dt=CORPSE_S + 1)
    assert task.targets_seen == 2 and task.expired_unattempted == 1 and task.skipped == 1
