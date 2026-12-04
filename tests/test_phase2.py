"""Fase 2: catálogo, viradas de dia, estoque, automações, bônus e o motor de tarefas.

Os dados imitam o formato real do jogo (gravação de 02/12/2026), sem dados de conta.
"""
import asyncio
import json
from datetime import datetime, timezone

import pytest

from bot.api import auto_set_packet
from bot.engine import BotEngine
from bot.tasks import (
    StockTask, automation_patch, choose_prey_species, incubator_plan, plan_purchases, prey_card,
)
from core.actions import ActionRejected, check_allowed
from core.config import AppConfig, GameAutomationConfig, InstanceConfig, StockConfig, StockRule
from core.recorder import TrafficRecorder
from core.session_stats import SessionStats
from core.state import GameState
from game import calendar
from game.catalog import DEFAULT_BALLS, ItemDB, build_shop


def ms(iso: str) -> float:
    return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp() * 1000


NOW_MS = 1796215531843  # servidorAgora visto na gravação (02/12/2026 09:45 de Brasília)

HUNTS = [
    {"slug": "paras", "nome": "Paras", "area": "kanto", "nivel": 5, "especies": [{"pokeId": 46, "nome": "Paras", "pontos": 15}]},
    {"slug": "onix", "nome": "Onix", "area": "kanto", "nivel": 30, "especies": [{"pokeId": 95, "nome": "Onix", "pontos": 15}]},
    {"slug": "dragonite", "nome": "Dragonite", "area": "kanto", "nivel": 90, "especies": [{"pokeId": 149, "nome": "Dragonite", "pontos": 15}]},
]

AUTOMATION = {
    "autoBallAteCapturar": False, "autoBallSemParar": False, "ballIds": [4],
    "autoRevive": True, "reviveIds": [205, 206], "autoPotion": True,
    "potionIds": [201, 202, 203, 204, 70070, 200], "hpLimiar": 0.3, "pvpAutoFila": False,
    "autoVoltarHunt": True, "autoLockShiny": True, "desistiuHunt": False,
    "prey": {"dia": "2026-12-01", "cartelas": [{"lista": [107, 68], "pk": 68, "bonus": "dano", "est": 1, "n": [0, 0, 0]}, None]},
}


def welcome(**eu_over) -> dict:
    eu = {
        "cheio": True, "nick": "teste", "level": 40, "gold": 100_000, "huntSlug": "paras", "noCentro": False,
        "servidorAgora": NOW_MS, "activeId": 1,
        "pokemons": [{"id": 1, "slot": 0, "nome": "Charmander", "level": 40, "speciesId": 4},
                     {"id": 2, "slot": None, "nome": "Rattata", "level": 3, "speciesId": 19}],
        "balls": {"1": 35, "4": 484}, "items": {"200": 208, "205": 42},
        "passe": {"ultimo": calendar.passe_day(NOW_MS) - 1, "degrau": 2, "ultimoVip": 0, "vipAte": 0},
        "automation": json.loads(json.dumps(AUTOMATION)),
        "chocadeira": {"total": 1, "ovos": []},
    }
    eu.update(eu_over)
    return {"t": "welcome", "hunts": HUNTS, "catalogoBolas": DEFAULT_BALLS, "estado": eu}


def game_state(**eu_over) -> GameState:
    st = GameState(clock=lambda: 1000.0)
    st.apply(welcome(**eu_over))
    return st


SHOP = build_shop(DEFAULT_BALLS, ItemDB())


# ---------------- estado e catálogo ----------------
def test_state_reads_real_field_names_and_server_clock():
    st = game_state()
    assert st.hunt_name("paras") == "Paras" and st.hunt_level("paras") == 5
    assert st.balls == {1: 35, 4: 484} and st.items[200] == 208
    assert st.server_now_ms() == pytest.approx(NOW_MS)
    assert st.species_name(95) == "Onix" and st.species_name(999) == "#999"


def test_shop_has_balls_potions_revives_with_icons():
    keys = [e.key for e in SHOP]
    assert keys[:4] == ["ball:1", "ball:2", "ball:3", "ball:4"]
    assert [e.id for e in SHOP if e.category == "heal"] == [200, 201, 202, 203, 204]
    assert [e.id for e in SHOP if e.category == "revive"] == [205, 206]
    assert SHOP[0].icon == "/assets/site/assets/ui/ball-poke.png"
    assert SHOP[2].icon == "/img/ball-super.png"
    assert next(e for e in SHOP if e.id == 200).icon == "/assets/site/assets/markitems/small_potion.png"


# ---------------- viradas de dia ----------------
def test_passe_day_matches_recording_and_turns_at_midnight_brasilia():
    passe = {"ultimo": 20789, "degrau": 2}
    assert calendar.passe_day(NOW_MS) == 20789
    assert calendar.passe_status(passe, NOW_MS)["claimed_today"]
    before = ms("2026-12-03T02:59:59")   # 23:59:59 em Brasília
    after = ms("2026-12-03T03:00:00")    # 00:00 em Brasília
    assert calendar.passe_status(passe, before)["claimed_today"]
    st = calendar.passe_status(passe, after)
    assert not st["claimed_today"] and st["degrau"] == 3
    assert calendar.passe_status(passe, after + 2 * calendar.DAY_MS)["broke"]


def test_prey_day_turns_at_18h_brasilia():
    assert calendar.prey_day_key(NOW_MS) == "2026-12-02"
    assert calendar.prey_day_key(ms("2026-12-02T20:59:59")) == "2026-12-02"   # 17:59 em Brasília
    assert calendar.prey_day_key(ms("2026-12-02T21:00:00")) == "2026-12-03"   # 18:00 em Brasília
    assert calendar.prey_next_reset_ms(NOW_MS) == ms("2026-12-02T21:00:00")


# ---------------- estoque ----------------
def stock(*rules, **kw) -> StockConfig:
    return StockConfig(rules=list(rules), **kw)


def test_stock_buys_up_to_target_when_below_minimum():
    cfg = stock(StockRule(kind="ball", id=4, enabled=True, below=500, target=2000))
    orders, _ = plan_purchases(SHOP, cfg, {4: 484}, {}, gold=1_000_000)
    assert [(o.entry.key, o.qty, o.cost) for o in orders] == [("ball:4", 1516, 1516 * 130)]
    orders, _ = plan_purchases(SHOP, cfg, {4: 600}, {}, gold=1_000_000)
    assert orders == []


def test_stock_respects_reserve_hour_cap_and_9999_per_order():
    rule = StockRule(kind="item", id=200, enabled=True, below=100, target=30_000)
    orders, _ = plan_purchases(SHOP, stock(rule), {}, {200: 0}, gold=10_000_000)
    assert orders[0].qty == 9999
    # reserva: sobra 5.000 de ouro para gastar -> 100 poções de 50
    orders, _ = plan_purchases(SHOP, stock(rule, gold_reserve=95_000), {}, {200: 0}, gold=100_000)
    assert orders[0].qty == 100
    # teto por hora já gasto
    orders, notes = plan_purchases(SHOP, stock(rule, max_spend_per_hour=1000), {}, {200: 0}, gold=10**9, spent_last_hour=1000)
    assert orders == [] and notes == ["teto de 1.000 ouro/h atingido"]


def test_stock_keeps_filling_until_target_after_crossing_minimum():
    rule = StockRule(kind="item", id=200, enabled=True, below=100, target=20_000)
    filling: set[str] = set()
    orders, _ = plan_purchases(SHOP, stock(rule), {}, {200: 50}, gold=10**9, filling=filling)
    assert orders[0].qty == 9999 and "item:200" in filling
    # já passou do mínimo, mas ainda não chegou no alvo: continua
    orders, _ = plan_purchases(SHOP, stock(rule), {}, {200: 10_049}, gold=10**9, filling=filling)
    assert orders[0].qty == 9951
    orders, _ = plan_purchases(SHOP, stock(rule), {}, {200: 20_000}, gold=10**9, filling=filling)
    assert orders == [] and "item:200" not in filling


def test_stock_ignores_disabled_and_skipped_rules():
    rules = (StockRule(kind="ball", id=1, enabled=False, below=100, target=200),
             StockRule(kind="ball", id=4, enabled=True, below=1000, target=2000))
    orders, _ = plan_purchases(SHOP, stock(*rules), {1: 0, 4: 0}, {}, gold=10**9, skip={"ball:4"})
    assert orders == []


# ---------------- automações do jogo ----------------
def test_auto_set_packet_is_complete_like_the_game_client():
    pkt = auto_set_packet(AUTOMATION, {"autoRevive": False})
    assert pkt == {
        "t": "auto.set", "autoBallAteCapturar": False, "autoBallSemParar": False, "ballIds": [4],
        "autoRevive": False, "reviveIds": [205, 206], "autoPotion": True,
        "potionIds": [201, 202, 203, 204, 70070, 200], "hpLimiar": 0.3, "autoVoltarHunt": True,
        "pvpAutoFila": False,
    }


def test_automation_patch_only_changes_what_differs_and_keeps_unknown_items():
    known_p, known_r = {200, 201, 202, 203, 204}, {205, 206}
    assert automation_patch(GameAutomationConfig(manage=True), AUTOMATION, known_p, known_r) == {}
    want = GameAutomationConfig(manage=True, potion_ids=[201, 202, 203, 204], hp_threshold=0.45, auto_revive=False)
    patch = automation_patch(want, AUTOMATION, known_p, known_r)
    assert patch == {"potionIds": [201, 202, 203, 204, 70070], "hpLimiar": 0.45, "autoRevive": False}


# ---------------- Prey ----------------
def test_prey_card_is_reset_when_the_day_turns():
    assert prey_card(AUTOMATION, "2026-12-01")["pk"] == 68
    assert prey_card(AUTOMATION, "2026-12-02") is None


def test_prey_species_prefers_current_hunt_then_hardest_reachable():
    st = game_state()  # caçando em Paras, time com Nv 40
    assert choose_prey_species([95, 46, 149], st) == 46
    st = game_state(huntSlug="dragonite")
    st.eu["pokemons"][0]["level"] = 40
    assert choose_prey_species([46, 95], st) == 95       # Onix (Nv 30) é a mais alta que o time aguenta
    assert choose_prey_species([777, 888], st) == 777     # nenhuma conhecida: a primeira


# ---------------- chocadeira ----------------
def test_incubator_plan():
    assert incubator_plan({"items": {}, "chocadeira": {"total": 1, "ovos": []}}).startswith("sem ovos")
    assert incubator_plan({"items": {"70092": 1, "70091": 2}, "chocadeira": {"total": 2, "ovos": [{"slot": 0, "ovo": "p2"}]}}) == (1, "p3", "Mystery Egg P3")
    assert incubator_plan({"items": {"70094": 1}, "chocadeira": {"total": 1, "ovos": [{"slot": 0, "ovo": "p2"}]}}).startswith("chocadeiras cheias")


# ---------------- motor de tarefas ----------------
class FakeHost:
    def __init__(self, state: GameState, cfg: InstanceConfig) -> None:
        self.state, self.cfg = state, cfg
        self.sent: list[dict] = []
        self.logs: list[str] = []
        self.online = True

    def is_online(self) -> bool:
        return self.online

    async def send(self, msg: dict) -> bool:
        check_allowed(msg)
        self.sent.append(msg)
        return True

    def shop(self):
        return SHOP

    def _log(self, text: str) -> None:
        self.logs.append(text)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def make_engine(**cfg_over):
    cfg = InstanceConfig(id="conta1", name="Conta 1",
                         stock=StockConfig(rules=[StockRule(kind="ball", id=4, enabled=True, below=500, target=1000)]),
                         **cfg_over)
    host = FakeHost(game_state(), cfg)
    clock = Clock()
    return BotEngine(host, clock=clock), host, clock


def test_engine_does_daily_bonuses_and_stock_then_waits_for_confirmation():
    engine, host, clock = make_engine()
    asyncio.run(engine.tick())
    assert [m["t"] for m in host.sent] == ["passe.resgatar", "prey.roletar", "shop.buy"]
    assert host.sent[1] == {"t": "prey.roletar", "cartela": 0, "categoria": "tudo", "dia": "2026-12-02", "n": 0}
    assert host.sent[2] == {"t": "shop.buy", "kind": "ball", "id": 4, "qty": 516}

    clock.t += 3
    asyncio.run(engine.tick())
    assert len(host.sent) == 3   # nada repetido enquanto espera a confirmação

    # o jogo confirma: Passe do dia, Prey rolado (sem espécie ainda), bolas compradas
    host.state.apply({"t": "estado", "estado": {
        "passe": {"ultimo": calendar.passe_day(NOW_MS), "degrau": 3},
        "automation": {**AUTOMATION, "prey": {"dia": "2026-12-02", "cartelas": [
            {"lista": [95, 46, 149], "pk": None, "bonus": "captura", "est": 2, "n": [0, 0, 0]}, None]}},
        "balls": {"1": 35, "4": 1000},
    }})
    clock.t += 3
    asyncio.run(engine.tick())
    assert host.sent[3] == {"t": "prey.escolher", "cartela": 0, "dia": "2026-12-02", "pk": 46}
    status = {s["key"]: s["status"] for s in engine.statuses()}
    assert status["passe"].startswith("resgatado hoje") and status["stock"] == "em dia"


def test_engine_does_nothing_when_paused_or_offline():
    engine, host, _ = make_engine(actions_enabled=False)
    asyncio.run(engine.tick())
    assert host.sent == []
    engine, host, _ = make_engine()
    host.online = False
    asyncio.run(engine.tick())
    assert host.sent == []


def test_engine_blames_the_last_task_for_a_game_error_and_backs_off():
    engine, host, clock = make_engine()
    asyncio.run(engine.tick())
    stock_task = next(t for t in engine.tasks if isinstance(t, StockTask))
    engine.on_server_error("shop.semOuro", "Ouro insuficiente")
    assert stock_task.retry_at > clock.t and "Ouro insuficiente" in stock_task.status
    clock.t += 10
    asyncio.run(engine.tick())
    assert sum(1 for m in host.sent if m["t"] == "shop.buy") == 1


# ---------------- ajustes vindos da gravação ----------------
def test_give_up_is_blocked_because_it_costs_xp():
    with pytest.raises(ActionRejected):
        check_allowed({"t": "centro.desistir"})
    check_allowed({"t": "centro.ir"})


def test_stats_split_pokemon_faint_from_trainer_knockout():
    st = SessionStats(clock=lambda: 0.0)
    st.reset()
    st.on_battle_events([{"k": "morte", "quem": "jogador", "id": 1},
                         {"k": "morte", "quem": "treinador"}, {"k": "xpPerdido", "qtd": 3783}])
    assert (st.total.faints, st.total.knockouts, st.total.xp_lost) == (1, 1, 3783)


def test_recorder_counts_but_never_saves_other_players_content(tmp_path):
    rec = TrafficRecorder(tmp_path)
    path = rec.open()
    rec.record("in", json.dumps({"t": "chat", "de": "alguem", "texto": "oi"}))
    rec.record("in", json.dumps({"t": "shiny.captura", "nick": "alguem"}))
    rec.record("in", json.dumps({"t": "estado", "estado": {}}))
    rec.close()
    saved = [json.loads(line)["t"] for line in path.read_text(encoding="utf-8").splitlines()]
    assert saved == ["estado"] and rec.counts["in:chat"] == 1


def test_old_config_files_get_phase2_defaults(tmp_path):
    f = tmp_path / "config.json"
    f.write_text('{"instances": [{"id": "conta1", "name": "Conta 1", "enabled": true}]}', encoding="utf-8")
    cfg = AppConfig.load(f)
    c1 = cfg.instance("conta1")
    assert c1.actions_enabled and c1.bonuses.passe and not c1.automation.manage and c1.stock.rules == []
    c1.stock.rules.append(StockRule(kind="ball", id=4, enabled=True, below=300, target=2000))
    cfg.save(f)
    assert AppConfig.load(f).instance("conta1").stock.rule("ball", 4).target == 2000
