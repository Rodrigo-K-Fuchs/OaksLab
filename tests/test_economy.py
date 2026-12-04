import asyncio
import json

from core.config import AppConfig, CaptureConfig, StockConfig, StockRule
from core.economy import SessionEconomy
from core.instance import Instance
from core import paths
from tests.test_phase4 import spawn, death
from ui.economy import economy_text


PRICES = {('ball', 1): 5, ('item', 200): 50, ('item', 205): 600}


def test_profit_counts_consumption_once_and_cash_counts_purchases():
    clock = [0]
    meter = SessionEconomy(lambda k, i: PRICES.get((k, i)), lambda: clock[0])
    meter.observe_balance(1000)
    meter.on_events([
        {'k': 'morte', 'quem': 'selvagem', 'ouro': 100},
        {'k': 'compra', 'gasto': 175, 'qtd': 3},
        {'k': 'bola', 'ballId': 1, 'sucesso': False},
        {'k': 'bola', 'ballId': 1, 'sucesso': True},
        {'k': 'cura', 'itemId': 200},
        {'k': 'capturado', 'pokemon': {'shiny': False}},
    ])
    clock[0] = 60
    meter.observe_balance(925)
    result = meter.snapshot()
    assert result['gross_gold'] == 100 and result['purchase_gold'] == 175
    assert result['consumable_gold'] == 60 and result['operating_profit'] == 40
    assert result['cash_change'] == -75 and result['other_cash_change'] == 0
    assert result['capture_rate_pct'] == 50 and result['ball_gold_per_capture'] == 10
    assert result['profit_per_hour'] == 2400


def test_unknown_prices_or_missing_item_ids_do_not_invent_profit():
    meter = SessionEconomy(lambda k, i: PRICES.get((k, i)))
    meter.observe_balance(100)
    meter.on_events([{'k': 'bola', 'ballId': 999, 'sucesso': False},
                     {'k': 'revive'}, {'k': 'cura', 'itemId': 200},
                     {'k': 'compra', 'gasto': 'bad'}, None])
    result = meter.snapshot()
    assert result['unpriced_uses'] == 2
    assert result['unknown_purchases'] == 1
    assert result['operating_profit'] is None and result['other_cash_change'] is None
    assert result['consumable_gold'] == 50
    assert 'indeterminado' in economy_text({'economy': result})


def test_failed_inputs_are_not_costs_safari_is_excluded_and_revives_are_counted():
    meter = SessionEconomy(lambda k, i: PRICES.get((k, i)))
    meter.on_events([{'k': 'ball.throw', 'ballId': 1}, {'k': 'erro', 'chave': 'bola.semCorpo'},
                     {'k': 'morte', 'quem': 'selvagem', 'safari': True, 'ouro': 99},
                     {'k': 'bola', 'safari': True, 'ballId': 1},
                     {'k': 'revive', 'itemId': 205}])
    result = meter.snapshot()
    assert result['balls_used'] == 0 and result['gross_gold'] == 0
    assert result['revive_gold'] == 600 and result['operating_profit'] == -600


def test_reconnect_excludes_offline_time_and_keeps_cash_baseline():
    clock = [0]
    meter = SessionEconomy(lambda *args: 5, lambda: clock[0])
    meter.observe_balance(1000)
    clock[0] = 10
    meter.pause()
    meter.pause()
    clock[0] = 100
    meter.observe_balance(1020)
    clock[0] = 110
    result = meter.snapshot()
    assert result['online_seconds'] == 20 and result['observation_gaps'] == 1
    assert result['cash_change'] == 20 and result['other_cash_change'] == 20


class Listener:
    def on_status(self, *args): pass
    def on_snapshot(self, *args): pass
    def on_log(self, *args): pass


def test_capture_restock_and_potion_cycle_reports_confirmed_costs(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, 'MEASURE_DIR', tmp_path)
    app = AppConfig()
    cfg = app.instances[0]
    cfg.capture = CaptureConfig(enabled=True, targets='all', ball_ids=[1])
    cfg.stock = StockConfig(gold_reserve=200, max_spend_per_hour=300, rules=[
        StockRule(kind='ball', id=1, enabled=True, below=2, target=5),
        StockRule(kind='item', id=200, enabled=True, below=1, target=3),
    ])
    cfg.bonuses.passe = cfg.bonuses.prey_free = cfg.bonuses.incubator = False
    instance = Instance(app, cfg, Listener())
    sent = []

    class Session:
        async def send(self, msg, valid=lambda: True):
            sent.append(msg)
            if msg['t'] == 'ball.throw':
                instance._handle({'t': 'estado', 'estado': {'balls': {'1': 0}}})
                instance._handle({'t': 'batalha', 'ev': [
                    {'k': 'bola', 'slot': msg['slot'], 'ballId': 1, 'sucesso': False}]})
            elif msg['t'] == 'shop.buy':
                entry = next(e for e in instance.shop() if (e.kind, e.id) == (msg['kind'], msg['id']))
                field = 'balls' if entry.kind == 'ball' else 'items'
                counts = dict(instance.state.eu.get(field) or {})
                counts[str(entry.id)] = counts.get(str(entry.id), 0) + msg['qty']
                cost = entry.price * msg['qty']
                instance._handle({'t': 'estado', 'estado': {field: counts, 'gold': instance.state.gold - cost}})
                instance._handle({'t': 'batalha', 'ev': [
                    {'k': 'compra', 'nome': entry.name, 'qtd': msg['qty'], 'gasto': cost}]})
            return {'ok': True}

    instance.session = Session()
    instance._handle({'t': 'welcome', 'hunts': [{'slug': 'paras', 'nivel': 1}], 'estado': {
        'gold': 1000, 'level': 10, 'huntSlug': 'paras', 'balls': {'1': 1}, 'items': {},
        'activeId': 1, 'pokemons': [{'id': 1, 'slot': 0, 'level': 10, 'hp': 100}],
    }})
    instance._handle({'t': 'batalha', 'ev': [spawn(1, 46, 'Paras'), death(1, 'Paras')]})

    async def run():
        for _ in range(3):
            await instance.engine.tick()
    asyncio.run(run())
    assert [msg['t'] for msg in sent] == ['ball.throw', 'shop.buy', 'shop.buy']
    assert instance.state.balls[1] == 5 and instance.state.items[200] == 3
    instance._handle({'t': 'batalha', 'ev': [{'k': 'cura', 'itemId': 200}]})
    s = instance.snapshot()
    assert s['economy']['purchase_gold'] == 175
    assert s['economy']['consumable_gold'] == 55
    assert s['restock']['spent_last_hour'] == 175 and s['restock']['budget'] == 125
    assert s['economy']['operating_profit'] == s['economy']['gross_gold'] - 55
    instance._save_observation(force=True)
    report = json.loads((tmp_path / 'conta1.session.json').read_text(encoding='utf-8'))
    assert report['economy']['purchase_gold'] == 175
    assert report['economy']['consumable_gold'] == 55
    assert 'nick' not in report and 'pokemons' not in report


def test_starting_balance_and_consumption_guard(tmp_path, monkeypatch):
    from bot.tasks import plan_purchases
    monkeypatch.setattr(paths, 'MEASURE_DIR', tmp_path)
    app = AppConfig()
    cfg = app.instances[0]
    cfg.stock.protect_starting_gold = True
    cfg.capture.protect_profit = True
    cfg.stock.rules = [StockRule(kind='ball', id=1, enabled=True, below=100, target=100)]
    instance = Instance(app, cfg, Listener())
    instance.state.eu = {'gold': 1000, 'items': {'200': 5},
                         'automation': {'autoPotion': True, 'potionIds': [200]}}
    instance.economy.observe_balance(1000)
    assert instance.effective_config().stock.gold_reserve == 1000
    assert cfg.stock.gold_reserve == 0  # effective floor does not overwrite a user's explicit floor
    assert not instance.capture_affordable(1)
    instance.economy.on_events([{'k': 'morte', 'quem': 'selvagem', 'ouro': 251}])
    instance.state.eu['gold'] = 1251
    assert instance.capture_affordable(1)
    orders, _ = plan_purchases(instance.shop(), instance.effective_config().stock, {}, {}, 1251)
    assert sum(order.cost for order in orders) <= 251
    instance.economy.on_events([{'k': 'cura', 'itemId': 200}] * 3)
    assert not instance.capture_affordable(1)  # remaining 101 cannot fund 5 + two 50-gold potions
    instance.economy.pause()
    instance.economy.observe_balance(1300)
    assert not instance.capture_affordable(1)  # unknown activity while disconnected


def test_shop_recheck_allows_consumption_but_rejects_insufficient_funds(tmp_path, monkeypatch):
    from core.instance import Status
    monkeypatch.setattr(paths, 'MEASURE_DIR', tmp_path)
    app = AppConfig()
    cfg = app.instances[0]
    cfg.access.mode = 'browser'
    cfg.stock = StockConfig(gold_reserve=1000, rules=[
        StockRule(kind='item', id=200, enabled=True, below=20, target=30)])
    instance = Instance(app, cfg, Listener())
    instance.state.welcomed = True
    instance.state.eu = {'gold': 2500, 'items': {'200': 10}}
    instance.status = Status.ONLINE
    checks = []
    class Session:
        async def send(self, msg, valid):
            instance.state.eu['items']['200'] = 9  # potion used while menus open
            checks.append(valid())
            instance.state.eu['gold'] = 1999  # 20 potions would violate the reserve
            checks.append(valid())
            instance.state.eu['gold'] = 2500
            instance.state.eu['items']['200'] = 30  # restock already arrived
            checks.append(valid())
            return {'ok': False, 'erro': 'cancelled'}
    instance.session = Session()
    asyncio.run(instance.send({'t': 'shop.buy', 'kind': 'item', 'id': 200, 'qty': 20}))
    assert checks == [True, False, False]
