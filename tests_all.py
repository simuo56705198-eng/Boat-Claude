"""
tests/test_all.py — Unit Tests for all RTPT modules
=====================================================
実行: pytest tests/test_all.py -v
"""
import pytest
import math
from copy import deepcopy


# ============================================================
# テスト用モックデータ
# ============================================================
def make_race_data(overrides=None):
    base = {
        "metadata": {"date": "20260301", "stadium": "住之江", "race_number": "5R"},
        "environment": {
            "temperature": 18.0, "weather": "晴", "wind_speed": 3.0,
            "water_temp": 14.0, "wave_height": 2, "wind_direction": "追い風"
        },
        "racelist": {
            str(i): {
                "name": f"選手{chr(64+i)}", "class": ["", "A1", "A2", "B1", "A1", "B1", "B2"][i],
                "weight": [0, 52.0, 54.0, 51.0, 53.0, 56.0, 50.0][i],
                "win_rate_national": [0, 7.50, 5.80, 4.20, 6.90, 3.80, 2.50][i],
                "motor_no": str(i*10), "motor_2ren": [0, 42.0, 35.0, 28.0, 38.0, 25.0, 20.0][i],
                "avg_st": [0, 0.14, 0.16, 0.18, 0.13, 0.19, 0.20][i],
                "exhibition_time": [0, 6.68, 6.72, 6.78, 6.65, 6.82, 6.90][i],
                "tilt": [0, -0.5, -0.5, 0.0, -0.5, 0.5, 1.0][i],
                "start_course": i,
                "start_exhibition_st": [None, ".12", ".15", ".17", ".14", ".18", ".19"][i],
                "parsed_st": [0, 0.12, 0.15, 0.17, 0.14, 0.18, 0.19][i],
            } for i in range(1, 7)
        },
        "odds": {
            "単勝": {"1": 2.5, "2": 5.0, "3": 8.0, "4": 4.0, "5": 12.0, "6": 25.0},
            "複勝": {"1": "1.2", "2": "1.8", "3": "2.5", "4": "1.5", "5": "3.5", "6": "6.0"},
            "2連単": {f"{i}-{j}": float(i*5+j*3) for i in range(1,7) for j in range(1,7) if i!=j},
            "2連複": {f"{min(i,j)}={max(i,j)}": float(i*3+j*2) for i in range(1,7) for j in range(i+1,7)},
            "3連単": {}, "3連複": {},
            "拡連複": {"1=2": "1.5-2.0", "1=3": "2.0-3.0", "1=4": "1.5-2.5"},
        },
    }
    if overrides:
        for k, v in overrides.items():
            if isinstance(v, dict) and k in base and isinstance(base[k], dict):
                base[k].update(v)
            else:
                base[k] = v
    return base


# ============================================================
# エンジン基本テスト
# ============================================================
class TestEngineBasic:
    def test_returns_required_keys(self):
        from rtpt_engine import analyze
        r = analyze(make_race_data(), 10000)
        for k in ["error", "boats", "targets", "summary", "warnings"]:
            assert k in r

    def test_no_error(self):
        from rtpt_engine import analyze
        assert analyze(make_race_data(), 10000)["error"] is None

    def test_six_boats(self):
        from rtpt_engine import analyze
        assert len(analyze(make_race_data(), 10000)["boats"]) == 6

    def test_probs_sum_to_one(self):
        from rtpt_engine import analyze
        boats = analyze(make_race_data(), 10000)["boats"]
        assert abs(sum(b["post_prob"] for b in boats) - 1.0) < 0.001

    def test_no_crash_zero_bankroll(self):
        from rtpt_engine import analyze
        assert analyze(make_race_data(), 0) is not None


# ============================================================
# 展示ST解析テスト
# ============================================================
class TestExhibitionST:
    def test_normal(self):
        from rtpt_engine import _parse_exhibition_st
        b = {"start_exhibition_st": ".12"}
        _parse_exhibition_st(b)
        assert abs(b["parsed_st"] - 0.12) < 0.001

    def test_flying(self):
        from rtpt_engine import _parse_exhibition_st
        b = {"start_exhibition_st": "F.03"}
        _parse_exhibition_st(b)
        assert abs(b["parsed_st"] - (-0.03)) < 0.001

    def test_late(self):
        from rtpt_engine import _parse_exhibition_st
        b = {"start_exhibition_st": "L"}
        _parse_exhibition_st(b)
        assert abs(b["parsed_st"] - 0.25) < 0.001


# ============================================================
# データ欠損テスト
# ============================================================
class TestEdgeCases:
    def test_missing_exhibition_warns(self):
        from rtpt_engine import analyze
        rd = make_race_data()
        for k in rd["racelist"]:
            rd["racelist"][k]["exhibition_time"] = 0
            rd["racelist"][k].pop("start_exhibition_st", None)
        r = analyze(rd, 10000)
        assert r["error"] is None
        assert any("展示" in w for w in r["warnings"])

    def test_missing_win_odds_errors(self):
        from rtpt_engine import analyze
        rd = make_race_data()
        rd["odds"]["単勝"] = {}
        assert analyze(rd, 10000)["error"] is not None

    def test_extreme_favorite(self):
        from rtpt_engine import analyze
        rd = make_race_data()
        rd["odds"]["単勝"] = {"1": 1.1, "2": 500, "3": 500, "4": 500, "5": 500, "6": 500}
        r = analyze(rd, 10000)
        assert r["boats"][0]["post_prob"] > 0.4


# ============================================================
# オッズバリデーターテスト
# ============================================================
class TestOddsValidator:
    def test_valid(self):
        from data_quality import OddsValidator
        r = OddsValidator().validate(make_race_data()["odds"])
        assert r["score"] > 0.5
        assert not r["errors"]

    def test_empty(self):
        from data_quality import OddsValidator
        assert OddsValidator().validate({})["valid"] is False

    def test_bad_format(self):
        from data_quality import OddsValidator
        odds = make_race_data()["odds"]
        odds["3連単"] = {"BAD-FORMAT": 5.0}
        r = OddsValidator().validate(odds)
        assert len(r["errors"]) > 0


# ============================================================
# Kelly制約テスト
# ============================================================
class TestKelly:
    def test_never_exceeds_bankroll(self):
        from rtpt_engine import analyze
        r = analyze(make_race_data(), 1000)
        if r["targets"]:
            total = sum(t["recommended_yen"] for t in r["targets"])
            assert total <= 1100  # 100円の丸め許容

    def test_no_negative(self):
        from rtpt_engine import analyze
        for t in analyze(make_race_data(), 10000)["targets"]:
            assert t["recommended_yen"] >= 0


# ============================================================
# 展開パターンモデルテスト
# ============================================================
class TestScenarioModel:
    def test_probs_sum_to_one(self):
        from scenario_model import ScenarioModel
        m = ScenarioModel("住之江")
        wp = {1: 0.35, 2: 0.18, 3: 0.12, 4: 0.20, 5: 0.08, 6: 0.07}
        c2b = {i: i for i in range(1, 7)}
        tri = m.compute_trifecta_probs(wp, c2b)
        assert abs(sum(tri.values()) - 1.0) < 0.01

    def test_120_permutations_covered(self):
        from scenario_model import ScenarioModel
        m = ScenarioModel("住之江")
        wp = {i: 1/6 for i in range(1, 7)}
        c2b = {i: i for i in range(1, 7)}
        tri = m.compute_trifecta_probs(wp, c2b)
        assert len(tri) == 120

    def test_favorite_has_highest_exacta(self):
        from scenario_model import ScenarioModel
        m = ScenarioModel("大村")  # イン強い場
        wp = {1: 0.50, 2: 0.15, 3: 0.10, 4: 0.12, 5: 0.08, 6: 0.05}
        c2b = {i: i for i in range(1, 7)}
        tri = m.compute_trifecta_probs(wp, c2b)
        exacta = m.compute_exacta_probs(tri)
        best = max(exacta, key=exacta.get)
        assert best[0] == 1  # 1号艇が1着の組が最上位

    def test_harville_fallback(self):
        from scenario_model import ScenarioModel
        m = ScenarioModel("住之江")
        wp = {1: 0.30, 2: 0.20, 3: 0.15, 4: 0.15, 5: 0.12, 6: 0.08}
        tri = m.compute_trifecta_probs(wp, {})  # コース情報なし→フォールバック
        assert abs(sum(tri.values()) - 1.0) < 0.01


# ============================================================
# ベット最適化テスト
# ============================================================
class TestBetOptimizer:
    def test_deduplication(self):
        from bet_optimizer import BetOptimizer, BetCandidate
        opt = BetOptimizer()
        candidates = [
            BetCandidate("2連単", "1-2", 0.30, 5.0),
            BetCandidate("2連複", "1=2", 0.45, 3.0),
        ]
        result = opt.optimize(candidates, 10000)
        # 同じペアなので1つに絞られるべき
        assert len(result["targets"]) <= 1
        assert len(result["removed_duplicates"]) >= 1

    def test_kelly_respects_max_ratio(self):
        from bet_optimizer import BetOptimizer, BetCandidate
        opt = BetOptimizer(max_bet_ratio=0.20)
        candidates = [BetCandidate("2連単", "1-2", 0.90, 2.0)]
        result = opt.optimize(candidates, 10000)
        if result["targets"]:
            assert result["targets"][0]["recommended_yen"] <= 2100


# ============================================================
# 潮汐テスト
# ============================================================
class TestTide:
    def test_simple_calculator(self):
        from tide_data import SimpleTideCalculator
        from datetime import datetime
        calc = SimpleTideCalculator()
        result = calc.estimate_tide_state("鳴門", datetime(2026, 3, 9, 14, 0))
        assert result["tide_state"] in ("high", "low", "ebb", "flood")
        assert 0 <= result["confidence"] <= 1.0

    def test_non_tidal_venue(self):
        from tide_data import TideInjector
        inj = TideInjector()
        assert not inj.is_tidal_venue("びわこ")
        assert inj.is_tidal_venue("鳴門")


# ============================================================
# レース適性テスト
# ============================================================
class TestRaceSuitability:
    def test_clear_race_scores_high(self):
        from race_selector import RaceSuitabilityScorer
        r = RaceSuitabilityScorer().score(make_race_data())
        assert r["score"] >= 40

    def test_chaotic_race_scores_low(self):
        from race_selector import RaceSuitabilityScorer
        rd = make_race_data()
        for k in rd["racelist"]:
            rd["racelist"][k]["class"] = "B2"
        rd["odds"]["単勝"] = {str(i): 6.0 for i in range(1, 7)}
        rd["environment"]["wind_speed"] = 8
        rd["environment"]["wave_height"] = 6
        r = RaceSuitabilityScorer().score(rd)
        assert r["score"] < 50


# ============================================================
# α信頼度テスト
# ============================================================
class TestAlphaAdapter:
    def test_default_reliability(self):
        from alpha_adapter import AlphaReliabilityTracker
        tracker = AlphaReliabilityTracker(state_file="/tmp/test_alpha_state.json")
        assert tracker.get_reliability("VoidExploit") == 1.0

    def test_apply_no_change_for_default(self):
        from alpha_adapter import AlphaReliabilityTracker
        tracker = AlphaReliabilityTracker(state_file="/tmp/test_alpha_state.json")
        alpha = {i: 1.2 for i in range(1, 7)}
        reasons = {1: ["VoidExploit(ΔST=0.10→×1.30)"], 2: [], 3: [], 4: [], 5: [], 6: []}
        adjusted = tracker.apply_to_alpha(alpha, reasons)
        # デフォルト信頼度=1.0なので変化なし
        assert abs(adjusted[1] - 1.2) < 0.001


# ============================================================
# 設定管理テスト
# ============================================================
class TestConfig:
    def test_load_defaults(self):
        from config import load_config
        cfg = load_config()
        assert cfg["kelly_fraction"] == 0.25
        assert cfg["initial_bankroll"] == 10000

    def test_all_keys_present(self):
        from config import load_config, DEFAULTS
        cfg = load_config()
        for k in DEFAULTS:
            assert k in cfg
