"""XP comparisons must use current strength and the same observed reward bonus."""
import pytest

from bot.meter import HuntMeter, Sample
from bot.planner import Planner
from core.config import ModeConfig
from game.combat import xp_per_kill
from tests.test_phase3 import DB, game_state


def test_old_level_measurements_cannot_override_current_simulation():
    state = game_state()
    meter = HuntMeter()
    # Includes an old faint: neither its low XP nor its old risk may describe
    # the much stronger current Pokemon.
    meter.samples['paras|1'] = Sample(seconds=1200, kills=10, xp_trainer=1,
                                     xp_pokemon=1, level=10, faints=10)
    planner = Planner(DB)
    expected = planner.best_pokemon_for(state, 'paras', ModeConfig(), None, 'xp', pokemon_ids={1})
    actual = planner.best_pokemon_for(state, 'paras', ModeConfig(), meter, 'xp', pokemon_ids={1})
    assert actual.trust == 0 and actual.sample_level is None
    assert actual.xp_h == expected.xp_h and actual.viable == expected.viable
    assert meter.samples['paras|1'].level == 10  # no destructive history rewrite


def test_level_comparison_rejects_delevelled_samples_too():
    meter = HuntMeter()
    meter.samples['paras|1'] = Sample(level=40)
    assert meter.get('paras', 1, level=35) is None
    assert meter.get('paras', 1, level=44) is not None
    assert meter.get('paras', 1, level=45) is None


def calibration(meter, state, *, trainer=2, pokemon=3):
    state.eu['huntSlug'], state.eu['activeId'] = 'paras', 1
    meter.observe(state)
    base = xp_per_kill(state.hunt_level('paras'))
    meter.on_battle_events([{'k':'morte', 'quem':'selvagem',
                            'xpTreinador':base * trainer, 'xpPokemon':base * pokemon}])


def test_observed_bonuses_apply_to_unvisited_hunts_and_both_xp_targets():
    state = game_state()
    meter = HuntMeter()
    calibration(meter, state)
    planner = Planner(DB)
    baseline = planner.best_pokemon_for(state, 'bulbasaur', ModeConfig(), None, 'xp_pokemon', pokemon_ids={1})
    current = planner.best_pokemon_for(state, 'bulbasaur', ModeConfig(), meter, 'xp_pokemon', pokemon_ids={1})
    assert current.trust == 0 and current.rewards_calibrated
    assert current.xp_h == pytest.approx(baseline.xp_h * 2)
    assert current.xp_pokemon_h == pytest.approx(baseline.xp_pokemon_h * 3)
    row = current.as_row()
    assert row['score'] == row['xp_pokemon_h'] and row['basis'] == 'simulated'
    assert row['pokemon_xp_multiplier'] == 3


def test_measured_pace_is_repriced_with_current_bonus_not_old_boost():
    state = game_state()
    meter = HuntMeter()
    calibration(meter, state)
    meter.samples['paras|1'] = Sample(seconds=600, kills=100, xp_trainer=80000,
                                     xp_pokemon=80000, level=40)
    row = Planner(DB).best_pokemon_for(state, 'paras', ModeConfig(), meter, 'xp_pokemon', pokemon_ids={1})
    assert row.trust == 1 and row.kills_h == 600
    base = xp_per_kill(state.hunt_level('paras'))
    assert row.xp_h == 600 * base * 2
    assert row.xp_pokemon_h == 600 * base * 3
    assert row.as_row()['basis'] == 'measured'


def test_reward_calibration_expires_and_never_transfers_to_other_pokemon():
    now = [100.0]
    meter = HuntMeter(clock=lambda: now[0])
    state = game_state()
    calibration(meter, state)
    assert meter.reward_multipliers(1) == (2, 3)
    assert meter.reward_multipliers(2) is None
    now[0] += 121
    assert meter.reward_multipliers(1) is None
    assert not meter.reward_snapshot()['available']
    calibration(meter, state, trainer=1, pokemon=1)
    assert meter.reward_multipliers(1) == (1, 1)
    meter.pause()
    assert meter.reward_multipliers(1) is None
