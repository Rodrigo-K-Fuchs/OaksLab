import asyncio
import json
from types import SimpleNamespace

import pytest

from bot.restock import adaptive_demands
from bot.tasks import StockTask, plan_purchases
from core import paths
from core.config import AdaptiveStockConfig, AppConfig, InstanceConfig, StockConfig, StockRule
from core.hunt_economy import HuntEconomy, HuntSample
from core.instance import Instance, Status
from core.state import GameState
from game.catalog import DEFAULT_BALLS, ItemDB, build_shop
from tests.test_economy import Listener

SHOP = build_shop(DEFAULT_BALLS, ItemDB())


def state():
    return GameState(welcomed=True, eu={'huntSlug': 'bulbasaur', 'activeId': 1, 'gold': 10000,
        'pokemons': [{'id': 1, 'nome': 'Charmander', 'level': 38, 'speciesId': 4, 'slot': 0}],
        'balls': {'4': 37}, 'items': {'200': 500},
        'automation': {'autoPotion': True, 'potionIds': [200], 'hpLimiar': 0.5}},
        hunts=[{'slug': 'bulbasaur', 'nome': 'Bulbasaur', 'nivel': 20}, {'slug': 'paras', 'nome': 'Paras', 'nivel': 10}])


def stock(**kwargs):
    return StockConfig(adaptive=AdaptiveStockConfig(enabled=True), rules=[
        StockRule(kind='ball', id=4, enabled=True, below=565, target=575),
        StockRule(kind='item', id=200, enabled=True, below=4720, target=4730)], **kwargs)


def measured(tmp_path=None):
    now = [0.0]
    cfg = InstanceConfig(id='test', name='Test')
    cfg.capture.enabled = True
    game = state()
    meter = HuntEconomy(tmp_path / 'hunts.json' if tmp_path else None,
        lambda kind, item: {('ball', 4): 130, ('item', 200): 50}.get((kind, item)),
        clock=lambda: now[0], wall=lambda: 100000 + now[0])
    meter.observe(game, cfg)
    return now, cfg, game, meter


def advance(now, meter, seconds):
    end = now[0] + seconds
    while now[0] < end:
        now[0] = min(end, now[0] + 30)
        meter.tick()


def events(kills=0, balls=0, potions=0, success=False):
    return ([{'k': 'morte', 'quem': 'selvagem', 'ouro': 251}] * kills
            + [{'k': 'bola', 'ballId': 4, 'sucesso': success}] * balls
            + [{'k': 'cura', 'itemId': 200}] * potions)


def test_hunt_profit_includes_failed_balls_and_does_not_double_count_purchases():
    now, cfg, game, meter = measured()
    advance(now, meter, 600)
    meter.on_events(events(kills=100, balls=60, potions=60))
    meter.on_events([{'k': 'compra', 'gasto': 7800, 'qtd': 60}])
    row = meter.snapshot()['current']
    assert row['gold'] == 25100 and row['net_gold'] == 14300
    assert row['cost_h'] == 64800 and row['net_gold_h'] == 85800
    assert row['verdict'] == 'worth'
    assert row['captures'] == 0 and row['gold_per_capture'] is None
    assert meter.supply_rates(game, cfg) == {'ball:4': 360, 'item:200': 360}


def test_short_sample_unknown_costs_and_losses_are_not_presented_as_worthwhile():
    now, cfg, game, meter = measured()
    advance(now, meter, 60)
    meter.on_events(events(kills=10))
    assert meter.snapshot()['current']['verdict'] == 'measuring'
    advance(now, meter, 120)
    meter.on_events(events(balls=30))
    assert meter.snapshot()['current']['verdict'] == 'loss'
    meter.on_events([{'k': 'revive', 'itemId': 999}])
    row = meter.snapshot()['current']
    assert row['verdict'] == 'unknown' and row['net_gold_h'] is None


def test_hunt_pokemon_capture_policy_and_level_changes_have_separate_samples():
    now, cfg, game, meter = measured()
    original = meter.current_key
    advance(now, meter, 180)
    meter.on_events(events(kills=20, balls=12))
    cfg.actions_enabled = False
    meter.observe(game, cfg)
    assert meter.current_key != original and meter.supply_rates(game, cfg) == {}
    game.eu['huntSlug'] = 'paras'
    meter.observe(game, cfg)
    assert meter.snapshot()['current']['gold'] == 0
    game.eu['huntSlug'] = 'bulbasaur'
    cfg.actions_enabled = True
    meter.observe(game, cfg)
    assert meter.current_key == original and meter.snapshot()['current']['gold'] == 5020
    game.eu['pokemons'][0]['level'] = 43
    meter.observe(game, cfg)
    assert meter.snapshot()['current']['seconds'] == 0
    assert meter.supply_rates(game, cfg) == {}


def test_offline_time_special_areas_and_old_measurements_do_not_become_income(tmp_path):
    now, cfg, game, meter = measured(tmp_path)
    advance(now, meter, 180)
    meter.on_events(events(kills=20, balls=12))
    meter.pause()
    now[0] += 1800
    meter.observe(game, cfg)
    assert meter.snapshot()['current']['seconds'] == 180
    game.eu['safari'] = {'dentro': True}
    meter.observe(game, cfg)
    meter.on_events(events(kills=100, balls=100))
    assert meter.snapshot()['current']['gold'] == 5020
    meter.save(force=True)
    loaded = HuntEconomy(tmp_path / 'hunts.json', wall=lambda: 200000)
    assert loaded.snapshot()['profiles'][0]['verdict'] == 'stale'
    (tmp_path / 'old.json').write_text(json.dumps({'samples': {'bulbasaur|1': {'gold': 1000}}}))
    assert HuntEconomy(tmp_path / 'old.json').samples == {}


def test_faint_and_thin_margin_have_explicit_verdicts():
    now, cfg, game, meter = measured()
    advance(now, meter, 600)
    meter.on_events(events(kills=20, balls=38))  # 5020 loot - 4940 balls
    assert meter.snapshot()['current']['verdict'] == 'thin'
    meter.on_events([{'k': 'morte', 'quem': 'jogador'}])
    assert meter.snapshot()['current']['verdict'] == 'risk'


def test_adaptive_quantities_follow_hunt_consumption_and_safety_margin():
    cfg = stock()
    demands = adaptive_demands(cfg, {'ball:4': 120, 'item:200': 240})
    ball, potion = demands['ball:4'], demands['item:200']
    assert (ball.below, ball.target, ball.minimum_batch, ball.emergency_below) == (38, 150, 38, 8)
    assert (potion.below, potion.target, potion.minimum_batch) == (75, 300, 75)
    fast = adaptive_demands(cfg, {'ball:4': 240})['ball:4']
    assert fast.target == 2 * ball.target
    assert cfg.rules[0].target == 575  # no destructive rewrite of manual fallback
    assert adaptive_demands(cfg, {})['ball:4'].source == 'manual_until_measured'


def test_waits_for_batch_then_stops_topping_up_after_useful_partial_refill():
    cfg = stock(gold_reserve=1000)
    d = adaptive_demands(cfg, {'ball:4': 120, 'item:200': 240})
    orders, notes = plan_purchases(SHOP, cfg, {4: 37}, {200: 500}, gold=2000, demands=d)
    assert not orders and 'lote' in notes[0]
    filling = set()
    orders, _ = plan_purchases(SHOP, cfg, {4: 37}, {200: 500}, gold=11000, demands=d, filling=filling)
    assert [(o.entry.key, o.qty, o.cost) for o in orders] == [('ball:4', 76, 9880)]
    orders, _ = plan_purchases(SHOP, cfg, {4: 113}, {200: 500}, gold=11000, demands=d, filling=filling)
    assert orders == [] and 'ball:4' not in filling


def test_emergency_healing_precedes_balls_without_crossing_floor_or_hourly_cap():
    cfg = stock(gold_reserve=1000, max_spend_per_hour=600)
    d = adaptive_demands(cfg, {'ball:4': 120, 'item:200': 240})
    orders, _ = plan_purchases(SHOP, cfg, {4: 2}, {200: 5}, gold=10000, spent_last_hour=100, demands=d,
                              last_buy={'item:200': 100}, now=101)
    assert [(o.entry.key, o.qty) for o in orders] == [('item:200', 10)]
    assert sum(o.cost for o in orders) == 500
    orders, _ = plan_purchases(SHOP, cfg, {4: 0}, {200: 0}, gold=1000, demands=d)
    assert not orders


def test_cooldown_applies_to_normal_batches_and_survives_restart(tmp_path):
    cfg = stock()
    d = adaptive_demands(cfg, {'ball:4': 120, 'item:200': 240})
    task = StockTask(tmp_path / 'spend.json', wall_clock=lambda: 1000)
    task._last_buy['ball:4'] = 100
    task._save_spend(100)
    reopened = StockTask(tmp_path / 'spend.json', wall_clock=lambda: 1100)
    orders, notes = reopened.plan(SHOP, cfg, {4: 37}, {200: 500}, 10000, 200, d)
    assert not orders and 'intervalo' in notes[0]
    orders, _ = reopened.plan(SHOP, cfg, {4: 37}, {200: 500}, 10000, 401, d)
    assert orders


@pytest.mark.parametrize('kw', [dict(coverage_minutes=15, reorder_minutes=15),
    dict(emergency_minutes=16), dict(minimum_batch_minutes=61)])
def test_inconsistent_coverage_settings_are_rejected(kw):
    with pytest.raises(ValueError):
        AdaptiveStockConfig(**kw)


def test_instance_snapshot_and_input_guard_use_same_adaptive_plan(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, 'MEASURE_DIR', tmp_path)
    app = AppConfig()
    cfg = app.instances[0]
    cfg.stock = stock(gold_reserve=1000)
    cfg.access.mode = 'browser'
    cfg.capture.enabled = True
    inst = Instance(app, cfg, Listener())
    inst.state = state()
    inst.status = Status.ONLINE
    inst.hunt_economy.observe(inst.state, cfg)
    sample = inst.hunt_economy.samples[inst.hunt_economy.current_key]
    sample.seconds, sample.kills, sample.gold, sample.used = 600, 20, 5020, {'ball:4': 20, 'item:200': 40}
    checks = []
    class Session:
        async def send(self, msg, valid):
            checks.append(valid())
            inst.state.eu['gold'] = 1000
            checks.append(valid())
            return {'ok': False, 'erro': 'test'}
    inst.session = Session()
    snapshot = inst.snapshot()
    rule = next(r for r in snapshot['restock']['rules'] if r['key'] == 'ball:4')
    assert rule['target'] == 150 and rule['below'] == 38 and rule['next_qty'] == 69
    asyncio.run(inst.send({'t': 'shop.buy', 'kind': 'ball', 'id': 4, 'qty': 69}))
    assert checks == [True, False]
    inst.state.eu['gold'] = 10000
    inst.state.eu['huntSlug'] = 'paras'
    assert inst.restock_demands()['ball:4'].source == 'manual_until_measured'


def test_live_panel_exposes_cost_verdict_and_supply_runway():
    from PySide6.QtWidgets import QApplication
    from ui.hunt_profit import HuntProfitWidget, HuntSummary
    app = QApplication.instance() or QApplication([])
    now, cfg, game, meter = measured()
    advance(now, meter, 600)
    meter.on_events(events(kills=100, balls=60, potions=60))
    snapshot = {'hunt_economy': meter.snapshot(), 'restock': {'adaptive': {'enabled': True}, 'budget': 5000,
        'gold_reserve': 1000000, 'rules': [{'name': 'Ultra Ball', 'have': 120, 'below': 100, 'target': 400,
        'rate_h': 360, 'coverage_minutes': 20, 'source': 'measured', 'next_qty': 0, 'next_cost': 0}]}}
    panel = HuntProfitWidget(snapshot)
    summary = HuntSummary()
    summary.set_snapshot(snapshot)
    assert panel.verdict.text() == 'Vale a pena'
    assert panel.values['net_gold_h'].text() == '85.800'
    assert panel.supplies.item(0, 3).text() == '20 min'
    assert panel.history.item(0, 7).text() == '0/60'
    assert 'Vale a pena' in summary.text.text()
    meter.on_events([{'k': 'cura'}])
    snapshot['hunt_economy'] = meter.snapshot()
    panel.set_snapshot(snapshot)
    assert panel.verdict.text() == 'Custo incompleto' and panel.values['net_gold_h'].text() == '—'
    panel.close()
    summary.close()


def test_adaptive_settings_round_trip_and_window_constraints():
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication, QGroupBox
    from ui.views.instance_settings import InstanceSettingsDialog
    app = QApplication.instance() or QApplication([])
    class Icons(QObject):
        ready = Signal(str)
        def pixmap(self, *_args):
            return None
    icons = Icons()
    cfg = InstanceConfig(id='test', name='Test')
    cfg.stock = stock()
    dialog = InstanceSettingsDialog(cfg, SHOP, {}, icons)
    controls = [group for group in dialog.findChildren(QGroupBox)
                if group.title() == dialog.adaptive_on.title()]
    assert controls == [dialog.adaptive_on], "each restock setting must have one editable control"
    dialog.adaptive_fields['coverage_minutes'].setValue(10)
    dialog._save()
    saved = dialog.result_cfg.stock.adaptive
    assert saved.enabled and saved.coverage_minutes == 10
    assert saved.reorder_minutes == 9 and saved.minimum_batch_minutes == 10
    assert cfg.stock.adaptive.coverage_minutes == 60
    dialog.close()


def test_supply_forecast_survives_center_visit_but_does_not_count_center_time():
    now, cfg, game, meter = measured()
    advance(now, meter, 180)
    meter.on_events(events(kills=20, balls=12))
    game.eu['noCentro'] = True
    meter.observe(game, cfg)
    advance(now, meter, 120)
    assert meter.snapshot()['current']['seconds'] == 180
    assert meter.supply_rates(game, cfg)['ball:4'] == 240


def test_one_hour_cycle_makes_useful_batches_and_stays_above_reserve():
    cfg = stock(gold_reserve=10000)
    d = adaptive_demands(cfg, {'ball:4': 120, 'item:200': 240})
    task = StockTask()
    balls, items, gold = {4: 37}, {200: 500}, 20000
    purchases = []
    for now in range(0, 3600, 30):
        # Same profitable hunt: two kills, one throw and two potions per 30 s.
        gold += 502
        balls[4] -= 1
        items[200] -= 2
        orders, _ = task.plan(SHOP, cfg, balls, items, gold, now, d)
        if orders:
            order = orders[0]
            inventory = balls if order.entry.kind == 'ball' else items
            assert inventory[order.entry.id] > d[order.entry.key].emergency_below
            assert order.qty >= min(d[order.entry.key].minimum_batch,
                                    d[order.entry.key].target - inventory[order.entry.id])
            inventory[order.entry.id] += order.qty
            gold -= order.cost
            task._last_buy[order.entry.key] = now
            task.spend_log.append((now, order.cost))
            purchases.append((now, order.qty))
        assert gold >= 10000 and balls[4] > 0 and items[200] > 0
    assert 1 <= len(purchases) <= 3


def test_disabled_stock_never_proposes_a_purchase():
    cfg = stock()
    cfg.enabled = False
    orders, _ = plan_purchases(SHOP, cfg, {}, {}, 10000000)
    assert not orders


def test_unmeasured_large_stock_does_not_jump_a_shorter_measured_runway():
    cfg = stock()
    d = adaptive_demands(cfg, {'ball:4': 120})  # potion usage is not measured yet
    orders, _ = plan_purchases(SHOP, cfg, {4: 10}, {200: 4700}, gold=5000, demands=d)
    assert [(o.entry.key, o.qty) for o in orders] == [('ball:4', 38)]
