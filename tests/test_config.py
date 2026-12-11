"""Config validation (Configuration Summary) and grid expansion (spec §10)."""

from __future__ import annotations

import copy
from datetime import datetime

import pytest

from backtest_bot.config import (
    ConfigError,
    Params,
    expand_grid,
    fmt_num,
    load_config,
    parse_config,
)
from conftest import BASE_CONFIG, make_cfg, write_yaml

OPTIONS = {"symbol": "NIFTY", "instrument_type": "options", "starting_capital": 300000,
           "lot_size": 1, "contract_multiplier": 65}
FUTURES = {"symbol": "NIFTY", "instrument_type": "futures", "starting_capital": 500000,
           "lot_size": 1, "contract_multiplier": 65, "margin_pct": 0.12}
SPOT = {"symbol": "NIFTY", "instrument_type": "spot", "starting_capital": 100000,
        "lot_size": 10}


def problems(cfg: dict) -> list[str]:
    with pytest.raises(ConfigError) as e:
        parse_config(cfg)
    return e.value.problems


def test_base_config_is_valid():
    cfg = parse_config(make_cfg("x.duckdb"))
    assert cfg.re_entry_mode == "strict_reset"
    assert cfg.dynamic_position_sizing is False
    assert cfg.workers == 1


def test_every_problem_reported_at_once():
    cfg = make_cfg(instrument=dict(FUTURES, lot_size=0, bogus=1),
                   parameters={"sma_period": [7, 7], "timeframe": "7m"},
                   data_lookahead=-1)
    found = problems(cfg)
    assert len(found) >= 5
    text = "\n".join(found)
    assert "lot_size" in text and "bogus" in text and "duplicate value 7" in text
    assert "timeframe" in text and "data_lookahead" in text


def test_key_not_applying_to_type_rejected():
    found = problems(make_cfg(instrument=dict(SPOT, contract_multiplier=65)))
    assert any("contract_multiplier" in p and "unknown key" in p for p in found)
    found = problems(make_cfg(instrument=dict(OPTIONS, margin_pct=0.1)))
    assert any("margin_pct" in p for p in found)


def test_futures_requires_margin_pct():
    inst = dict(FUTURES)
    del inst["margin_pct"]
    assert any("margin_pct" in p for p in problems(make_cfg(instrument=inst)))


@pytest.mark.parametrize("bad", [True, "1", 1.5])
def test_strict_integer_types(bad):
    assert any("lot_size" in p for p in problems(make_cfg(instrument=dict(FUTURES, lot_size=bad))))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 0, -5])
def test_starting_capital_must_be_finite_positive(value):
    assert problems(make_cfg(instrument=dict(FUTURES, starting_capital=value)))


def test_datetime_dates_rejected():
    found = problems(make_cfg(start_date=datetime(2020, 1, 6, 9, 15)))
    assert any("start_date" in p for p in found)


def test_start_must_precede_end():
    cfg = make_cfg()
    cfg["end_date"] = cfg["start_date"]
    assert any("before end_date" in p for p in problems(cfg))


def test_margin_utilization_required_with_dynamic_sizing():
    found = problems(make_cfg(dynamic_position_sizing=True))
    assert any("margin_utilization" in p for p in found)
    parse_config(make_cfg(dynamic_position_sizing=True, margin_utilization=0.8))
    assert problems(make_cfg(dynamic_position_sizing=True, margin_utilization=1.5))


def test_derivative_grid_keys_required():
    cfg = make_cfg(instrument=OPTIONS)
    del cfg["parameters"]["hedge_strikes_away"]
    del cfg["parameters"]["days_to_expiry"]
    found = problems(cfg)
    assert any("hedge_strikes_away" in p for p in found)
    assert any("days_to_expiry" in p for p in found)


def test_spot_only_needs_no_derivative_keys():
    cfg = make_cfg(instrument=SPOT)
    for k in ("days_to_expiry", "hedge_strikes_away", "force_close_before_days_remain_expiry"):
        del cfg["parameters"][k]
    parse_config(cfg)


def test_duplicate_instrument_rejected():
    cfg = make_cfg()
    cfg["instrument_list"] = [FUTURES, dict(FUTURES, starting_capital=1.0)]
    assert any("duplicate instrument" in p for p in problems(cfg))
    cfg["instrument_list"] = [FUTURES, OPTIONS]  # same symbol, different type: fine
    parse_config(cfg)


def test_empty_list_rejected():
    assert any("non-empty" in p for p in problems(make_cfg(parameters={"sma_period": []})))


def test_duplicate_float_and_int_rejected():
    assert problems(make_cfg(parameters={"atr_multiplier": [3, 3.0]}))


# --- grid expansion --------------------------------------------------------

def _cells(instruments, **params):
    cfg = make_cfg()
    cfg["instrument_list"] = instruments
    cfg["parameters"] = dict(BASE_CONFIG["parameters"], **params)
    return expand_grid(parse_config(cfg))


def test_full_enumeration_and_order():
    cells = _cells([FUTURES], timeframe=["1h", "4h"], sma_period=[7, 14],
                   atr_multiplier=[2.5, 3])
    assert len(cells) == 8
    assert cells[0].combo_id == "tf1h_sma7_atr1_mult2.5_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"
    assert cells[1].combo_id == "tf1h_sma7_atr1_mult3_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"
    assert cells[-1].combo_id == "tf4h_sma14_atr1_mult3_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"


def test_non_applicable_keys_collapse():
    cells = _cells([OPTIONS, FUTURES, SPOT], hedge_strikes_away=[2, 4],
                   days_to_expiry=[7, 14])
    by_type = {}
    for c in cells:
        by_type.setdefault(c.instrument.instrument_type, []).append(c.combo_id)
    assert len(by_type["options"]) == 4
    assert len(by_type["futures"]) == 2
    assert by_type["spot"] == ["tf4h_sma2_atr1_mult1_chk5m_nolsma_xatr_masma_entrycross_bothdir"]


def test_filter_period_dropped_when_filter_off():
    cells = _cells([SPOT], enable_long_sma_filter=[False, True],
                   long_sma_filter_period=[50, 200])
    assert [c.combo_id for c in cells] == [
        "tf4h_sma2_atr1_mult1_chk5m_nolsma_xatr_masma_entrycross_bothdir", "tf4h_sma2_atr1_mult1_chk5m_lsma50_xatr_masma_entrycross_bothdir",
        "tf4h_sma2_atr1_mult1_chk5m_lsma200_xatr_masma_entrycross_bothdir"]


def test_combo_id_formats():
    assert fmt_num(3.0) == "3" and fmt_num(2.5) == "2.5" and fmt_num(14) == "14"
    p = Params("4h", 7, 24, 3.0, 14, 4, 1, spread_type="credit")
    assert p.combo_id == "tf4h_sma7_atr24_mult3_chk5m_dte14_hedge4_credit_fcbd1_nolsma_xatr_masma_entrycross_bothdir"
    # a close-based exit has no ATR stop, so the ATR tokens are left out
    q = Params("4h", 7, 24, 3.0, exit_rule="close_below_prev_open", ma_type="ema",
               entry_mode="state", enable_short_positions=False)
    assert q.combo_id == "tf4h_sma7_nolsma_xcpo_maema_entrystate_longonly"


def test_warmup_candles():
    assert Params("4h", 7, 24, 3.0).warmup_candles == 72
    assert Params("4h", 100, 24, 3.0).warmup_candles == 100
    assert Params("4h", 7, 24, 3.0, enable_long_sma_filter=True,
                  long_sma_filter_period=200).warmup_candles == 200


def test_example_config_is_valid():
    from pathlib import Path
    cfg, cells = load_config(Path(__file__).parents[1] / "configs/example.yaml")
    assert cells and [c.number for c in cells] == list(range(1, len(cells) + 1))


# --- strict YAML -------------------------------------------------------------

def test_duplicate_yaml_key(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("start_date: 2020-01-01\nstart_date: 2020-01-02\n")
    with pytest.raises(ConfigError, match="duplicate key"):
        load_config(p)


@pytest.mark.parametrize("text,msg", [("", "empty"), ("- a\n- b\n", "mapping"),
                                      ("a: [1\n", "malformed")])
def test_bad_yaml(tmp_path, text, msg):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    with pytest.raises(ConfigError, match=msg):
        load_config(p)


def test_load_config_roundtrip(tmp_path):
    cfg = copy.deepcopy(make_cfg("db.duckdb"))
    _, cells = load_config(write_yaml(tmp_path / "c.yaml", cfg))
    assert len(cells) == 1


def test_example_config_shows_every_key():
    """configs/example.yaml documents every accepted key (some in the commented spot block)."""
    from pathlib import Path

    from backtest_bot.config import (
        FuturesHedgedInstrument, FuturesInstrument, OptionsInstrument, Parameters,
        RunConfig, SpotInstrument)
    text = (Path(__file__).parents[1] / "configs/example.yaml").read_text()
    for model in (RunConfig, OptionsInstrument, FuturesInstrument, SpotInstrument,
                  FuturesHedgedInstrument, Parameters):
        for key in model.model_fields:
            assert f"{key}:" in text, f"{model.__name__}.{key} missing from example.yaml"
    assert "instrument_type: spot" in text


# --- direction switches in the grid ------------------------------------------------

def test_direction_keys_are_grid_keys_not_instrument_keys():
    found = problems(make_cfg(instrument=dict(FUTURES, enable_short_positions=False)))
    assert any("enable_short_positions" in p and "unknown key" in p for p in found)


def test_direction_grid_drops_both_off_and_suffixes_combo_id():
    cells = _cells([FUTURES], enable_long_positions=[True, False],
                   enable_short_positions=[True, False])
    assert [c.combo_id for c in cells] == [
        "tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",
        "tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_longonly",
        "tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_shortonly"]
    assert [(c.params.enable_long_positions, c.params.enable_short_positions)
            for c in cells] == [(True, True), (True, False), (False, True)]


def test_direction_suffix_after_filter():
    cells = _cells([SPOT], enable_long_sma_filter=True, long_sma_filter_period=50,
                   enable_short_positions=False)
    assert cells[0].combo_id == "tf4h_sma2_atr1_mult1_chk5m_lsma50_xatr_masma_entrycross_longonly"


def test_both_directions_off_everywhere_rejected():
    with pytest.raises(ConfigError, match="nothing can trade"):
        _cells([FUTURES], enable_long_positions=False, enable_short_positions=False)



# --- cell numbers ---------------------------------------------------------------------

def test_cells_numbered_across_instruments():
    cells = _cells([FUTURES, SPOT], sma_period=[2, 3])
    assert [c.number for c in cells] == [1, 2, 3, 4]
    assert cells[0].folder_name == "001_tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"
    assert cells[3].folder_name == "004_tf4h_sma3_atr1_mult1_chk5m_nolsma_xatr_masma_entrycross_bothdir"
    assert cells[3].label == "NIFTY_spot/004_tf4h_sma3_atr1_mult1_chk5m_nolsma_xatr_masma_entrycross_bothdir"


def test_cell_number_width_grows_past_999():
    cells = _cells([FUTURES], sma_period=list(range(2, 1002)))
    assert cells[0].folder_name.startswith("0001_")
    assert cells[-1].folder_name.startswith("1000_")


# --- stop_check_timeframe ------------------------------------------------------------

def test_stop_check_timeframe_defaults_to_5m_and_is_a_grid_key():
    cfg = parse_config(make_cfg(parameters={"timeframe": "1h",
                                            "stop_check_timeframe": ["5m", "15m", "60m"]}))
    cells = expand_grid(cfg)
    assert [c.params.stop_check_timeframe for c in cells] == ["5m", "15m", "1h"]
    assert [c.combo_id for c in cells] == [
        "tf1h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",           # the default adds nothing
        "tf1h_sma2_atr1_mult1_chk15m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",
        "tf1h_sma2_atr1_mult1_chk1h_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",
    ]
    default = expand_grid(parse_config(make_cfg()))
    assert default[0].params.stop_check_timeframe == "5m"


def test_stop_check_spellings_collapse_to_one_cell():
    cells = expand_grid(parse_config(make_cfg(parameters={
        "timeframe": "1h", "stop_check_timeframe": ["60m", "1h"]})))
    assert len(cells) == 1 and cells[0].params.stop_check_timeframe == "1h"


@pytest.mark.parametrize("timeframe, check, needle", [
    ("1h", "1m", "not a whole multiple of the 5m base bars"),
    ("1h", "7m", "not a whole multiple of the 5m base bars"),
    ("1h", "45m", "timeframe 1h is not a whole multiple of stop_check_timeframe 45m"),
    ("1h", "2h", "stop_check_timeframe 2h is longer than timeframe 1h"),
    ("4h", "5minute", "invalid timeframe '5minute'"),
    ("4h", "1d", "stop_check_timeframe must be in minutes or hours"),
])
def test_stop_check_timeframe_validation(timeframe, check, needle):
    found = problems(make_cfg(parameters={"timeframe": timeframe,
                                          "stop_check_timeframe": check}))
    assert any(needle in p for p in found), found


def test_stop_check_timeframe_is_checked_against_every_signal_timeframe():
    found = problems(make_cfg(parameters={"timeframe": ["1h", "4h"],
                                          "stop_check_timeframe": ["15m", "2h"]}))
    assert found == ["parameters: stop_check_timeframe 2h is longer than timeframe 1h"]


@pytest.mark.parametrize("check", ["5m", "15m", "25m", "75m", "1h", "2h"])
def test_daily_signal_accepts_any_check_within_a_session(check):
    cfg = parse_config(make_cfg(parameters={"timeframe": "1d",
                                            "stop_check_timeframe": check}))
    assert expand_grid(cfg)[0].params.stop_check_timeframe == check


# --- spread_type (options only) ---------------------------------------------------

def test_spread_type_defaults_to_credit_and_keeps_the_combo_id():
    (cell,) = _cells([OPTIONS])
    assert cell.params.spread_type == "credit"
    assert cell.combo_id == "tf4h_sma2_atr1_mult1_chk5m_dte7_hedge1_credit_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"


def test_spread_type_grid_doubles_options_only():
    cells = _cells([OPTIONS, FUTURES, SPOT], spread_type=["credit", "debit"])
    by_type = {}
    for c in cells:
        by_type.setdefault(c.instrument.instrument_type, []).append(c)
    assert [c.combo_id for c in by_type["options"]] == [
        "tf4h_sma2_atr1_mult1_chk5m_dte7_hedge1_credit_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",
        "tf4h_sma2_atr1_mult1_chk5m_dte7_hedge1_debit_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"]
    assert [c.params.spread_type for c in by_type["options"]] == ["credit", "debit"]
    assert len(by_type["futures"]) == 1 and by_type["futures"][0].params.spread_type is None
    assert len(by_type["spot"]) == 1


@pytest.mark.parametrize("bad", ["Debit", "iron_condor", True, ["credit", "credit"], []])
def test_spread_type_validation(bad):
    found = problems(make_cfg(instrument=OPTIONS, parameters={"spread_type": bad}))
    assert any("spread_type" in p for p in found)


def test_spread_type_is_not_an_instrument_key():
    found = problems(make_cfg(instrument=dict(OPTIONS, spread_type="debit")))
    assert any("spread_type" in p and "unknown key" in p for p in found)


# --- spread_type: long_option (one bought ATM option) ------------------------------

def test_long_option_combo_id_drops_the_hedge_distance():
    (cell,) = _cells([OPTIONS], spread_type="long_option")
    assert cell.params.hedge_strikes_away is None
    assert cell.combo_id == "tf4h_sma2_atr1_mult1_chk5m_dte7_longopt_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"


def test_long_option_collapses_hedge_values():
    cells = _cells([OPTIONS], spread_type=["credit", "long_option"],
                   hedge_strikes_away=[2, 4])
    assert [c.combo_id for c in cells] == [
        "tf4h_sma2_atr1_mult1_chk5m_dte7_hedge2_credit_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",
        "tf4h_sma2_atr1_mult1_chk5m_dte7_longopt_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir",
        "tf4h_sma2_atr1_mult1_chk5m_dte7_hedge4_credit_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"]
    assert [c.params.spread_type for c in cells] == ["credit", "long_option", "credit"]


def test_long_option_alone_needs_no_hedge_strikes_away():
    cfg = make_cfg(instrument=OPTIONS, parameters={"spread_type": "long_option"})
    del cfg["parameters"]["hedge_strikes_away"]
    (cell,) = expand_grid(parse_config(cfg))
    assert cell.combo_id == "tf4h_sma2_atr1_mult1_chk5m_dte7_longopt_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"


@pytest.mark.parametrize("spread", ["credit", "debit", ["long_option", "debit"]])
def test_hedge_strikes_away_still_required_for_spreads(spread):
    cfg = make_cfg(instrument=OPTIONS, parameters={"spread_type": spread})
    del cfg["parameters"]["hedge_strikes_away"]
    assert any("hedge_strikes_away is required" in p for p in problems(cfg))


def test_long_option_is_ignored_by_other_types():
    cells = _cells([FUTURES, SPOT], spread_type=["credit", "long_option"])
    assert len(cells) == 2
    assert all(c.params.spread_type is None for c in cells)


# --- continuous futures series and roll after force-close (spec §3, §8) -------------

def test_continuous_keys_default_to_index_and_add_nothing_to_combo_id():
    (cell,) = _cells([FUTURES])
    p = cell.params
    assert (p.signal_source, p.roll_days_before_expiry, p.adjustment,
            p.roll_on_force_close) == ("index", None, None, False)
    assert cell.combo_id == "tf4h_sma2_atr1_mult1_chk5m_dte7_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir"


def test_continuous_combo_ids():
    cells = _cells([FUTURES], signal_source=["index", "continuous_future"],
                   roll_days_before_expiry=[5, 8], adjustment=["add", "ratio"],
                   days_to_expiry=9, roll_on_force_close=[False, True])
    ids = [c.combo_id for c in cells]
    # index drops the roll settings: 1 index + 2 × 2 continuous, each × 2 roll flags
    assert len(ids) == 10
    assert "tf4h_sma2_atr1_mult1_chk5m_dte9_sigidx_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir" in ids
    assert "tf4h_sma2_atr1_mult1_chk5m_dte9_sigidx_fcbd1_rollfc_nolsma_xatr_masma_entrycross_bothdir" in ids
    assert "tf4h_sma2_atr1_mult1_chk5m_dte9_cf5_add_fcbd1_norollfc_nolsma_xatr_masma_entrycross_bothdir" in ids
    assert "tf4h_sma2_atr1_mult1_chk5m_dte9_cf8_ratio_fcbd1_rollfc_nolsma_xatr_masma_entrycross_bothdir" in ids


def test_continuous_keys_apply_to_futures_only():
    cells = _cells([OPTIONS, SPOT, FUTURES], signal_source=["index", "continuous_future"],
                   roll_on_force_close=[False, True], days_to_expiry=9)
    by_type = {}
    for c in cells:
        by_type.setdefault(c.instrument.instrument_type, []).append(c.params)
    assert len(by_type["options"]) == 2 and len(by_type["spot"]) == 1  # options: roll only
    assert len(by_type["futures"]) == 4
    assert by_type["options"][0].signal_source is None
    assert {p.roll_on_force_close for p in by_type["options"]} == {False, True}
    assert by_type["spot"][0].roll_on_force_close is None


def test_roll_on_force_close_needs_force_close_before_days_to_expiry():
    found = problems(make_cfg(instrument=FUTURES, parameters={
        "roll_on_force_close": [False, True], "days_to_expiry": [1, 7],
        "force_close_before_days_remain_expiry": 1}))
    assert any("force_close_before_days_remain_expiry < days_to_expiry, got 1 >= 1" in p
               for p in found)
    # without roll_on_force_close the same expiry settings are fine
    parse_config(make_cfg(instrument=FUTURES, parameters={
        "days_to_expiry": [1, 7], "force_close_before_days_remain_expiry": 1}))


def test_bad_continuous_values_are_rejected():
    found = problems(make_cfg(instrument=FUTURES, parameters={
        "signal_source": "futures", "adjustment": "mult", "roll_days_before_expiry": 0}))
    text = " ".join(found)
    assert "signal_source" in text and "adjustment" in text
    assert "roll_days_before_expiry" in text


def test_signal_timeframe_any_multiple_of_5m():
    def ids(tfs, chk="5m"):
        cfg = parse_config(make_cfg("x.duckdb", parameters={
            "timeframe": tfs, "stop_check_timeframe": chk}))
        return [c.params.timeframe for c in expand_grid(cfg)]
    assert ids(["15m", "60m", "90m", "1d"]) == ["15m", "1h", "90m", "1d"]
    with pytest.raises(ConfigError, match="not a whole multiple"):
        parse_config(make_cfg("x.duckdb", parameters={"timeframe": ["7m"]}))
    with pytest.raises(ConfigError, match="not a whole multiple"):
        parse_config(make_cfg("x.duckdb", parameters={"timeframe": ["25m"],
                                                      "stop_check_timeframe": "10m"}))
