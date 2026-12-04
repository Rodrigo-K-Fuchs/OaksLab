"""Regression: XP investment must work through planning, input guards and diagnostics."""
import asyncio
import json

import pytest

from bot.tasks import plan_purchases
from core import paths
from core.config import AppConfig, ModeConfig, StockConfig, StockRule
from core.diagnostics import Diagnostics
from core.hunt_economy import HuntEconomy
from core.instance import Instance, Status
from tests.test_adaptive import SHOP, state, stock, measured, advance, events
from tests.test_economy import Listener
from tests.test_phase4 import spawn, death
from ui.economy import economy_text


def instance(tmp_path, monkeypatch, *, mode='xp', spend=True):
    monkeypatch.setattr(paths, 'MEASURE_DIR', tmp_path)
    app = AppConfig()
    cfg = app.instances[0]
    cfg.mode = ModeConfig(mode=mode, spend_for_xp=spend)
    cfg.stock = StockConfig(gold_reserve=1000, protect_starting_gold=True, max_spend_per_hour=500,
        rules=[StockRule(kind='item', id=200, enabled=True, below=20, target=30)])
    cfg.capture.enabled = cfg.capture.protect_profit = True
    cfg.capture.targets = 'all'
    cfg.capture.ball_ids = [1]
    cfg.bonuses.passe = cfg.bonuses.prey_free = cfg.bonuses.incubator = False
    inst = Instance(app, cfg, Listener())
    inst.state = state()
    inst.state.eu.update(gold=1500, items={'200': 5}, balls={'1': 2})
    inst.economy.observe_balance(2000)
    inst.economy.observe_balance(1500)  # manual purchases put cash below opening balance
    inst.economy.on_events([{'k': 'cura', 'itemId': 200}])  # negative operating profit
    inst.status = Status.ONLINE
    return inst


def test_xp_budget_uses_fixed_floor_and_preserves_hourly_limit(tmp_path, monkeypatch):
    inst = instance(tmp_path, monkeypatch)
    cfg = inst.effective_config()
    assert cfg.stock.gold_reserve == 1000 and not cfg.stock.protect_starting_gold
    assert not cfg.capture.protect_profit
    assert inst.cfg.stock.protect_starting_gold and inst.cfg.capture.protect_profit
    orders, _ = plan_purchases(inst.shop(), cfg.stock, {}, {200: 5}, 1500, spent_last_hour=100)
    assert [(o.qty, o.cost) for o in orders] == [(8, 400)]
    orders, notes = plan_purchases(inst.shop(), cfg.stock, {}, {}, 1000)
    assert not orders and 'reserva bloqueia' in notes[0]
    inst.economy.observe_balance(5000)  # no moving cash floor in XP mode
    assert inst.effective_config().stock.gold_reserve == 1000


@pytest.mark.parametrize('mode,spend', [('gold', True), ('hunt', True), ('off', True), ('xp', False)])
def test_other_modes_and_existing_configs_keep_saved_guards(tmp_path, monkeypatch, mode, spend):
    inst = instance(tmp_path, monkeypatch, mode=mode, spend=spend)
    assert inst.effective_config().stock.gold_reserve == 2000
    assert inst.effective_config().capture.protect_profit
    assert not inst.cfg.xp_spending_enabled
    assert not ModeConfig(mode='xp').spend_for_xp


def test_mode_switch_reapplies_guards_and_separates_capture_measurements(tmp_path, monkeypatch):
    inst = instance(tmp_path, monkeypatch)
    investment_context = HuntEconomy.context(inst.state, inst.cfg)
    updated = inst.cfg.model_copy(deep=True)
    updated.mode.mode = 'gold'
    inst.update_config(updated)
    assert inst.effective_config().stock.gold_reserve == 2000
    assert inst.effective_config().capture.protect_profit
    assert HuntEconomy.context(inst.state, inst.cfg) != investment_context


def test_xp_capture_and_restock_reach_input_but_reserve_is_rechecked(tmp_path, monkeypatch):
    inst = instance(tmp_path, monkeypatch)
    inst.cfg.access.mode = 'browser'
    inst.engine.on_battle_events([spawn(1, 46, 'Paras'), death(1, 'Paras')])
    sent = []
    class Session:
        async def send(self, msg, valid):
            assert valid()
            sent.append(msg)
            if msg['t'] == 'shop.buy':
                inst.state.eu['gold'] = 1000
                assert not valid()  # never exceed the user's explicit reserve
            return {'ok': True}
    inst.session = Session()
    async def run():
        capture = next(t for t in inst.engine.tasks if t.key == 'capture')
        from bot.tasks import Ctx
        ctx = Ctx(inst.state, inst.effective_config(), inst.engine.api, inst.shop(),
                  inst.engine.clock(), 0, lambda *_: None, capture_affordable=inst.capture_affordable)
        await capture.run(ctx)
        assert [m['t'] for m in sent] == ['ball.throw']
        await inst.send({'t': 'shop.buy', 'kind': 'item', 'id': 200, 'qty': 10})
    asyncio.run(run())
    assert [m['t'] for m in sent] == ['ball.throw', 'shop.buy']
    assert inst.diagnostics.actions[-1]['action'] == 'shop.buy'


def test_adaptive_reserve_block_is_not_misreported_as_batch_wait():
    cfg = stock(gold_reserve=2000)
    orders, notes = plan_purchases(SHOP, cfg, {}, {}, gold=1500)
    assert not orders and 'reserva bloqueia' in notes[0] and 'lote' not in notes[0]
    assert '1.500' in notes[0] and '2.000' in notes[0]


def test_diagnostic_file_explains_policy_and_records_only_allowed_action_fields(tmp_path, monkeypatch):
    inst = instance(tmp_path, monkeypatch)
    inst.state.eu.update(nick='PRIVATE-NAME', token='PRIVATE-TOKEN', chat='PRIVATE-CHAT')
    inst.diagnostics.action({'t': 'shop.buy', 'kind': 'item', 'id': 200, 'qty': 10,
                             'token': 'PRIVATE-TOKEN', 'chat': 'PRIVATE-CHAT'}, 'confirmed')
    inst._save_observation(force=True)
    text = (tmp_path / 'conta1.session.json').read_text(encoding='utf-8')
    saved = json.loads(text)
    assert saved['schema_version'] == 2 and saved['mode']['spend_for_xp']
    assert saved['restock']['policy'] == 'xp_investment' and saved['restock']['budget'] == 500
    assert not saved['capture_policy']['protect_profit']
    assert saved['diagnostics']['recent_actions'][-1]['qty'] == 10
    assert saved['diagnostics']['code_fingerprint'] and saved['diagnostics']['task_state']
    assert not any(value in text for value in ('PRIVATE-NAME', 'PRIVATE-TOKEN', 'PRIVATE-CHAT'))
    inst.cfg.mode.mode = 'gold'
    snapshot = inst.snapshot()
    assert snapshot['restock']['budget_blocked']
    assert 'REPOSIÇÃO BLOQUEADA' in economy_text(snapshot)
    assert '2.000' in economy_text(snapshot)


def test_diagnostics_are_bounded_and_mark_pending_orders():
    from bot.tasks import StockTask, PendingBuy
    recorder = Diagnostics(paths.ROOT, clock=lambda: 123)
    for i in range(50):
        recorder.action({'t': 'shop.buy', 'qty': i}, 'awaiting_result')
    task = StockTask()
    task._pending = PendingBuy(SHOP[0], 2, 10, 50, 100, 120)
    task.retry_at = 140
    result = recorder.snapshot([task], 110)
    assert len(result['recent_actions']) == 40 and result['recent_actions'][0]['qty'] == 10
    assert result['task_state'][0]['pending_purchase']['confirm_in_seconds'] == 10
    assert result['task_state'][0]['retry_in_seconds'] == 30


def test_xp_ui_keeps_cost_visible_and_does_not_hide_faint_risk():
    from PySide6.QtWidgets import QApplication
    from ui.hunt_profit import HuntProfitWidget, HuntSummary
    app = QApplication.instance() or QApplication([])
    now, cfg, game, meter = measured()
    advance(now, meter, 600)
    meter.on_events(events(kills=100, balls=100, potions=300))
    snapshot = {'hunt_economy': meter.snapshot(), 'restock': {'enabled': True, 'policy': 'xp_investment',
                'gold_reserve': 1000, 'budget': 500}}
    panel, summary = HuntProfitWidget(snapshot), HuntSummary()
    summary.set_snapshot(snapshot)
    assert panel.verdict.text() == 'Investindo em XP'
    assert panel.values['net_gold_h'].text().startswith('-')
    assert 'Investindo em XP' in summary.text.text()
    assert 'reserva 1.000' in economy_text(snapshot)
    meter.on_events([{'k': 'morte', 'quem': 'jogador'}])
    snapshot['hunt_economy'] = meter.snapshot()
    panel.set_snapshot(snapshot)
    assert panel.verdict.text() == 'Risco de desmaio'
    panel.close()
    summary.close()


def test_settings_preview_matches_mode_and_saves_opt_in(tmp_path, monkeypatch):
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication
    from ui.views.instance_settings import InstanceSettingsDialog
    app = QApplication.instance() or QApplication([])
    class Icons(QObject):
        ready = Signal(str)
        def pixmap(self, *_args): return None
    inst = instance(tmp_path, monkeypatch, spend=False)
    icons = Icons()
    dialog = InstanceSettingsDialog(inst.cfg, inst.shop(), inst.snapshot(), icons)
    assert 'reserva efetiva 2.000' in dialog.stock_budget_preview.text()
    dialog.xp_spending.setChecked(True)
    assert 'reserva efetiva 1.000' in dialog.stock_budget_preview.text()
    dialog._save()
    assert dialog.result_cfg.mode.spend_for_xp
    assert dialog.result_cfg.stock.protect_starting_gold and dialog.result_cfg.capture.protect_profit
    assert not inst.cfg.mode.spend_for_xp
    dialog.close()
