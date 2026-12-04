"""Correções da revisão de 02/12/2026: compras, lista de ações, gravador, config,
ciclo de vida da conta, medição, modos e culpa de erros.

Cada teste reproduz o problema encontrado e trava o comportamento corrigido.
"""
import asyncio
import json
import shutil
import subprocess

import pytest

import core.instance as instance_mod
from bot.api import GameApi
from bot.engine import BotEngine
from bot.meter import HuntMeter
from bot.tasks import PasseTask, StockTask
from browser.session import build_hook_script
from core import paths
from core.actions import ALLOWED_TYPES, ActionRejected, check_allowed
from core.config import AppConfig, InstanceConfig, ModeConfig, StockConfig, StockRule
from core.instance import Instance, Status
from core.recorder import TrafficRecorder
from tests import test_phase2 as p2
from tests import test_phase3 as p3


# ================================================================= estoque
def stock_engine(spend_path=None, wall=lambda: 1_000_000.0, host_cls=p2.FakeHost, **stock_kw):
    rule = StockRule(kind="item", id=200, enabled=True, below=500, target=1000)
    cfg = InstanceConfig(id="conta1", name="Conta 1", stock=StockConfig(rules=[rule], **stock_kw))
    host = host_cls(p2.game_state(), cfg)          # 208 Small Potion, 100.000 de ouro
    clock = p2.Clock()
    task = StockTask(spend_path=spend_path, wall_clock=wall)
    return BotEngine(host, tasks=[task], clock=clock), host, clock, task


def buys(host) -> list[dict]:
    return [m for m in host.sent if m["t"] == "shop.buy"]


def set_items(host, **items) -> None:
    host.state.apply({"t": "estado", "estado": {"items": {k.lstrip("_"): v for k, v in items.items()}}})


def test_using_a_potion_does_not_confirm_a_purchase():
    engine, host, clock, task = stock_engine()
    p2.asyncio.run(engine.tick())
    assert buys(host) == [{"t": "shop.buy", "kind": "item", "id": 200, "qty": 792}]
    set_items(host, _200=207)                      # gastou uma poção na luta: a quantidade "mudou"
    for _ in range(5):
        clock.t += 3
        asyncio.run(engine.tick())
    assert len(buys(host)) == 1                    # antes: comprava de novo a cada 3 s
    clock.t += 10                                  # passou o prazo de 20 s sem confirmar
    asyncio.run(engine.tick())
    assert task.failures == 1 and task.retry_at > clock.t and "não confirmou" in task.status
    clock.t += 30
    asyncio.run(engine.tick())
    assert len(buys(host)) == 1                    # espera o backoff (1 min)
    clock.t = task.retry_at + 0.1
    asyncio.run(engine.tick())
    assert len(buys(host)) == 2


def test_purchase_confirms_when_the_count_rises():
    engine, host, clock, task = stock_engine()
    asyncio.run(engine.tick())
    set_items(host, _200=1000)
    clock.t += 3
    asyncio.run(engine.tick())
    assert task.failures == 0 and task.status == "em dia" and len(buys(host)) == 1


def test_compra_event_records_real_cost_and_raises_the_price():
    engine, host, clock, task = stock_engine()
    asyncio.run(engine.tick())                     # 792 × 50 = 39.600 estimado
    engine.on_battle_events([{"k": "compra", "nome": "Small Potion", "qtd": 792, "gasto": 79_200}])
    assert task.spent_last_hour(clock.t) == 79_200
    assert [e.price for e in task.priced_shop(p2.SHOP) if e.key == "item:200"] == [100]
    assert any("custou 100" in line for line in host.logs)
    # o próximo pedido já usa o preço real: com 100.000 e reserva 60.000 cabem 400, não 800
    task.filling.add("item:200")
    from bot.tasks import plan_purchases
    orders, _ = plan_purchases(task.priced_shop(p2.SHOP), StockConfig(
        rules=[StockRule(kind="item", id=200, enabled=True, below=500, target=5000)], gold_reserve=60_000),
        {}, {200: 0}, gold=100_000)
    assert orders[0].qty == 400 and orders[0].cost == 40_000


def test_hour_cap_survives_a_restart(tmp_path):
    spend = tmp_path / "conta1.spend.json"
    wall = [1_000_000.0]
    engine, host, clock, task = stock_engine(spend, wall=lambda: wall[0], max_spend_per_hour=50_000)
    asyncio.run(engine.tick())
    assert buys(host)[0]["qty"] == 792             # 39.600 de 50.000
    assert spend.exists()

    wall[0] += 600                                 # app reiniciado 10 min depois (relógio do motor recomeça)
    engine, host, clock, task = stock_engine(spend, wall=lambda: wall[0], max_spend_per_hour=50_000)
    clock.t = 5.0
    asyncio.run(engine.tick())
    assert buys(host)[0]["qty"] == 208             # sobram 10.400 no teto: 208 × 50

    wall[0] += 3600                                # uma hora depois o teto volta inteiro
    engine, host, clock, task = stock_engine(spend, wall=lambda: wall[0], max_spend_per_hour=50_000)
    asyncio.run(engine.tick())
    assert buys(host)[0]["qty"] == 792


class RefusingHost(p2.FakeHost):
    async def send(self, msg: dict) -> bool:
        self.sent.append(msg)
        return False


def test_failed_send_backs_off_instead_of_retrying_every_tick():
    engine, host, clock, task = stock_engine(host_cls=RefusingHost)
    asyncio.run(engine.tick())
    assert task.failures == 1 and task.retry_at > clock.t
    for _ in range(5):
        clock.t += 3
        asyncio.run(engine.tick())
    assert len(host.sent) == 1


# ================================================================= lista de ações
def api_packets() -> list[dict]:
    sent: list[dict] = []

    async def capture(msg):
        sent.append(msg)
        return True

    api = GameApi(capture)

    async def all_calls():
        await api.buy("item", 200, 100)
        await api.set_automation({"autoPotion": True}, {"hpLimiar": 0.4})
        await api.claim_passe()
        await api.prey_roll_free(0, "2026-12-02")
        await api.prey_choose(0, "2026-12-02", 46)
        await api.place_egg(0, "p2")
        await api.throw_ball(1, 3)
        await api.select_hunt("paras")
        await api.set_active(2)
        await api.go_center()
        await api.heal()

    asyncio.run(all_calls())
    return sent


def test_allowed_types_are_exactly_what_the_bot_sends():
    packets = api_packets()
    for m in packets:
        check_allowed(m)
    assert {m["t"] for m in packets} == set(ALLOWED_TYPES)


@pytest.mark.parametrize("msg", [
    {"t": "shop.buy", "kind": "item", "id": 200, "qty": 0},
    {"t": "shop.buy", "kind": "item", "id": 200, "qty": 10_000},
    {"t": "shop.buy", "kind": "item", "id": 200, "qty": True},
    {"t": "shop.buy", "kind": "item", "id": 200, "qty": "100"},
    {"t": "shop.buy", "kind": "item", "id": 200, "qty": 1.5},
    {"t": "shop.buy", "kind": "gemas", "id": 200, "qty": 1},
    {"t": "shop.buy", "kind": "item", "qty": 1},
    {"t": "prey.roletar", "cartela": 0, "categoria": "tudo", "dia": "2026-12-02", "n": 1},
    {"t": "prey.roletar", "cartela": 0, "categoria": "tudo", "dia": "2026-12-02", "n": False},
    {"t": "prey.roletar", "cartela": 0, "categoria": "dano", "dia": "2026-12-02", "n": 0},
    {"t": "market.comprar", "id": 1, "qtd": 1, "preco": 10, "moeda": "gemas", "sorteioUi": 1},
    {"t": "market.comprarLote", "qtd": 1, "precoMax": 10, "totalMax": 10},
    {"t": "boss.entrar"},
])
def test_money_and_paid_actions_are_rejected(msg):
    with pytest.raises(ActionRejected):
        check_allowed(msg)


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="Node.js não instalado")
def test_hook_js_applies_the_same_field_rules():
    harness = """
globalThis.window = globalThis;
globalThis.location = { href: 'https://pokeidle.io/app', host: 'pokeidle.io' };
globalThis.WebSocket = class { static OPEN = 1; };
""" + build_hook_script() + """
const s = (m) => window.__pokebot.send(m).erro;
console.log(JSON.stringify([
  s({t: 'shop.buy', kind: 'item', id: 200, qty: 100}),
  s({t: 'shop.buy', kind: 'item', id: 200, qty: 10000}),
  s({t: 'prey.roletar', cartela: 0, categoria: 'tudo', dia: 'x', n: 0}),
  s({t: 'prey.roletar', cartela: 0, categoria: 'tudo', dia: 'x', n: 1}),
  s({t: 'market.comprar', moeda: 'gemas'}),
  s({t: '__proto__'}),
]));
"""
    assert "__ALLOWED_TYPES__" not in harness and "__FIELD_RULES__" not in harness
    out = subprocess.run([NODE, "-e", harness], capture_output=True, text=True, timeout=30, check=True).stdout
    ok_buy, big_buy, free_roll, paid_roll, market, proto = json.loads(out)
    assert ok_buy == "desconectado" and free_roll == "desconectado"   # passou das regras; só não há socket
    assert "qty" in big_buy and "'n'" in paid_roll
    assert "bloqueada" in market and "bloqueada" in proto


# ================================================================= gravador
def saved_lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_recorder_redacts_keys_by_pattern_and_ignores_case(tmp_path):
    rec = TrafficRecorder(tmp_path)
    path = rec.open()
    rec.record("in", json.dumps({
        "t": "hello", "deviceId": "abc", "accessToken": "x", "Email": "a@b.c", "emailConta": "d@e.f",
        "tokenNovo": "y", "codigo2fa": "123456", "passe": {"degrau": 2}, "lista": [{"Token": "z", "nivel": 3}],
    }))
    rec.close()
    data = saved_lines(path)[0]["data"]
    for k in ("deviceId", "accessToken", "Email", "emailConta", "tokenNovo", "codigo2fa"):
        assert data[k] == "***", k
    assert data["passe"] == {"degrau": 2}                    # Passe de Batalha não é senha
    assert data["lista"] == [{"Token": "***", "nivel": 3}]
    text = path.read_text(encoding="utf-8")
    assert "a@b.c" not in text and "123456" not in text


def test_recorder_never_writes_chat_or_raw_text(tmp_path):
    rec = TrafficRecorder(tmp_path)
    path = rec.open()
    rec.record("out", json.dumps({"t": "chat.send", "texto": "meu segredo"}))
    rec.record("out", json.dumps({"t": "amigo.dm.enviar", "para": "fulano", "texto": "oi"}))
    rec.record("in", "token=abc123 qualquer coisa")
    rec.record("out", json.dumps({"t": "shop.buy", "kind": "item", "id": 200, "qty": 1}))
    rec.close()
    text = path.read_text(encoding="utf-8")
    assert "segredo" not in text and "fulano" not in text and "abc123" not in text
    assert [l["t"] for l in saved_lines(path)] == ["(nao-json)", "shop.buy"]
    assert rec.counts["out:chat.send"] == 1 and rec.counts["out:amigo.dm.enviar"] == 1


def test_recorder_survives_odd_frames_and_never_overwrites(tmp_path):
    rec = TrafficRecorder(tmp_path)
    first = rec.open()
    for raw in ('{"t": null}', '{"t": 5}', '[1, 2]', b"\x00\x01"):
        rec.record("in", raw)                                # antes: AttributeError em t.startswith
    rec.close()
    assert rec.counts["in:(sem t)"] == 2
    again = TrafficRecorder(tmp_path)
    assert again.open() != first                             # duas gravações no mesmo segundo
    again.close()


def test_recording_is_off_by_default():
    assert InstanceConfig(id="x", name="X").record_traffic is False


# ================================================================= config
def test_broken_config_opens_with_defaults_and_keeps_a_copy(tmp_path):
    f = tmp_path / "config.json"
    f.write_text('{"instances": [', encoding="utf-8")       # truncado no meio da gravação
    cfg = AppConfig.load(f)
    assert cfg.load_problem and len(cfg.instances) == 4
    backups = list(tmp_path.glob("config.quebrado-*.json"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == '{"instances": ['
    cfg.save(f)
    assert AppConfig.load(f).load_problem is None
    assert not list(tmp_path.glob("*.tmp"))                  # gravação atômica não deixa sobra


# ================================================================= ciclo de vida da conta
class FakeSession:
    made: list["FakeSession"] = []
    hold = False                                             # True: start() espera release

    def __init__(self, profile_dir, url, channel, on_frame, on_event, headless=False, **_deck):
        self.on_frame, self.on_event = on_frame, on_event
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False
        FakeSession.made.append(self)

    async def start(self, pw, on_closed):
        self.on_closed = on_closed
        self.started.set()
        if FakeSession.hold:
            await self.release.wait()

    async def stop(self):
        self.closed = True

    async def set_zoom(self, percent):
        self.zoom = percent

    async def send(self, msg, *, valid=lambda: True):
        return {"ok": bool(valid())}


class Listener:
    def __init__(self):
        self.statuses: list[str] = []

    def on_status(self, instance_id, status, detail):
        self.statuses.append(status.value)

    def on_snapshot(self, instance_id, snapshot):
        pass

    def on_log(self, instance_id, text):
        pass


@pytest.fixture
def make_instance(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "MEASURE_DIR", tmp_path / "measure")
    monkeypatch.setattr(paths, "RECORDINGS_DIR", tmp_path / "rec")
    monkeypatch.setattr(instance_mod, "BrowserSession", FakeSession)
    monkeypatch.setattr(instance_mod.ITEM_DB, "ensure_loaded", lambda: True)
    monkeypatch.setattr(instance_mod.SPECIES_DB, "ensure_loaded", lambda: False)
    FakeSession.made = []
    FakeSession.hold = False

    def make(**cfg_over):
        cfg = AppConfig()
        ic = cfg.instances[0].model_copy(update=cfg_over)
        return Instance(cfg, ic, Listener())
    return make


def welcome_frame() -> str:
    return json.dumps(p2.welcome())


def test_stop_while_opening_closes_the_browser(make_instance):
    FakeSession.hold = True

    async def scenario():
        inst = make_instance()
        start = asyncio.ensure_future(inst.start(None))
        await asyncio.sleep(0)
        session = FakeSession.made[0]
        await session.started.wait()
        assert inst.browser_open and inst.status == Status.STARTING
        stop = asyncio.ensure_future(inst.stop())
        await asyncio.sleep(0)
        session.release.set()                                # o Chrome termina de abrir depois do Parar
        await asyncio.gather(start, stop)
        assert session.closed and not inst.browser_open and inst.status == Status.STOPPED
        assert not inst._tasks                               # nada de motor rodando sem navegador
        session.on_frame("in", welcome_frame())              # frames da sessão fechada não contam
        assert inst.status == Status.STOPPED

    asyncio.run(scenario())


def test_error_keeps_browser_tracked_and_start_does_not_open_a_second_one(make_instance):
    async def scenario():
        inst = make_instance()
        await inst.start(None)
        session = FakeSession.made[0]
        session.on_frame("in", welcome_frame())
        assert inst.status == Status.ONLINE
        session.on_frame("in", json.dumps({"t": "erro", "chave": "login.limiteOnlineIp"}))
        assert inst.status == Status.ERROR and inst.browser_open and inst.snapshot()["browser_open"]
        await inst.start(None)                               # antes: abria outro Chrome no mesmo perfil
        assert len(FakeSession.made) == 1
        session.on_event("ws-close", {"code": 4001})
        assert inst.status == Status.SESSION_ELSEWHERE and inst.browser_open
        await inst.stop()
        assert session.closed and inst.status == Status.STOPPED and not inst._tasks
        await inst.start(None)
        assert len(FakeSession.made) == 2 and inst.browser_open
        await inst.stop()

    asyncio.run(scenario())


def test_window_closed_by_user_stops_once(make_instance):
    async def scenario():
        inst = make_instance()
        await inst.start(None)
        session = FakeSession.made[0]
        session.on_closed()
        session.on_closed()                                  # aba e contexto avisam juntos
        assert not inst.browser_open
        assert len(inst._background) == 1                    # um só fechamento, não dois
        await asyncio.wait_for(asyncio.gather(*inst._background), 5)   # espera o fechamento, sem depender de tempo
        assert inst.status == Status.STOPPED and not inst._tasks
        assert inst.listener.statuses.count("parada") == 1

    asyncio.run(scenario())


def test_malformed_frames_never_escape(make_instance):
    async def scenario():
        inst = make_instance(record_traffic=True)
        await inst.start(None)
        session = FakeSession.made[0]
        for raw in ('{"t": null}', '{"t": "estado", "estado": 5}', '{"t": "batalha", "ev": [5, null]}',
                    '{"t": "erro", "chave": 5}', "não é json"):
            session.on_frame("in", raw)                      # antes: exceção dentro do callback do Playwright
        session.on_event("ws-close", None)
        await inst.stop()

    asyncio.run(scenario())


def test_meter_and_hunt_time_only_count_while_online(make_instance):
    t = [0.0]
    inst = make_instance()
    inst.meter = HuntMeter(None, clock=lambda: t[0])
    inst.state = p2.game_state()                             # caçando em paras, ativo 1
    inst.status = Status.RECONNECTING                        # estado guardado é velho
    for _ in range(600):
        t[0] += 1
        inst._pulse()
    sample = inst.meter.get("paras", 1)
    assert sample is None or sample.seconds == 0
    inst.status = Status.ONLINE
    for _ in range(10):
        t[0] += 1
        inst._pulse()
    assert inst.meter.get("paras", 1).seconds == pytest.approx(9)


# ================================================================= modos
def test_stuck_in_center_does_not_loop_hunt_select():
    engine, host, clock, task = p3.make(ModeConfig(mode="xp"), [p3.choice("paras", 900)],
                                        noCentro=True, huntSlug="paras")
    p3.tick(engine)                                          # chegou no Centro: espera a volta automática
    clock.t += 46
    p3.tick(engine)
    assert host.sent == [{"t": "hunt.select", "slug": "paras"}]
    for _ in range(5):                                       # 15 s depois, ainda no Centro
        clock.t += 3
        p3.tick(engine)
    assert len(host.sent) == 1 and task.failures == 0
    clock.t += 10                                            # prazo da confirmação vencido
    p3.tick(engine)
    assert task.failures == 1 and task.retry_at > clock.t
    clock.t += 30
    p3.tick(engine)
    assert len(host.sent) == 1                               # antes: um hunt.select a cada ~12 s, sem fim


def test_leaving_the_center_confirms_hunt_select():
    engine, host, clock, task = p3.make(ModeConfig(mode="xp"), [p3.choice("paras", 900)],
                                        noCentro=True, huntSlug="paras")
    p3.tick(engine)
    clock.t += 46
    p3.tick(engine)
    assert host.sent == [{"t": "hunt.select", "slug": "paras"}]
    p3.arrive(host, noCentro=False)
    clock.t += 3
    p3.tick(engine)
    assert task.failures == 0 and task._pending is None


def test_one_refusal_counts_as_one_failure():
    engine, host, clock, task = p3.make(ModeConfig(mode="xp"), [p3.choice("shellder", 900)])
    p3.tick(engine)
    engine.on_server_error("hunt.bloqueada", "não pode agora")
    assert task.failures == 1
    clock.t = task.retry_at + 0.1
    p3.tick(engine)
    assert task.failures == 1 and host.sent[-1] == {"t": "hunt.select", "slug": "shellder"}
    assert len(host.sent) == 2                               # antes: falhava de novo sem reenviar


# ================================================================= culpa dos erros do jogo
def test_game_error_is_blamed_on_the_matching_task():
    engine, host, clock = p2.make_engine()
    asyncio.run(engine.tick())                               # Passe, Prey e Estoque enviam no mesmo tique
    passe = next(t for t in engine.tasks if isinstance(t, PasseTask))
    stock = next(t for t in engine.tasks if isinstance(t, StockTask))
    engine.on_server_error("passe.jaResgatado", "Você já resgatou hoje")
    assert passe.failures == 1 and stock.failures == 0 and stock._pending is not None


def test_unknown_error_with_several_senders_blames_nobody():
    engine, host, clock = p2.make_engine()
    asyncio.run(engine.tick())
    engine.on_server_error("geral.qualquer", "algo deu errado")
    assert all(t.failures == 0 for t in engine.tasks)
