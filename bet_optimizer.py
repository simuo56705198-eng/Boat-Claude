"""
bet_optimizer.py — Bet Type Selection + Correlated Portfolio Kelly
===================================================================
問題: 同じ予測（例: 1号艇と2号艇が上位に来る）に対して、
      2連単/2連複/拡連複/3連単/3連複のどれで買うのが最も効率的か。
      また、相関するベット群のKelly最適配分をどう算出するか。

解決:
  1. 同一予測に対する券種間EV比較 → 最も効率的な券種を選択
  2. 重複ベットの排除（同じ予測を複数券種で買わない）
  3. 相関行列を考慮したMulti-Bet Kelly近似
  4. 分散対効率のトレードオフ管理
"""
import math
import itertools
from typing import Dict, List, Tuple, Optional
from collections import defaultdict


class BetCandidate:
    """1つの賭け候補"""
    __slots__ = ['bet_type', 'combo', 'prob', 'odds', 'ev',
                 'boats_involved', 'prediction_key']

    def __init__(self, bet_type, combo, prob, odds):
        self.bet_type = bet_type
        self.combo = combo
        self.prob = prob
        self.odds = odds
        self.ev = prob * odds
        self.boats_involved = self._extract_boats(combo)
        self.prediction_key = self._make_prediction_key(bet_type, combo)

    def _extract_boats(self, combo: str) -> set:
        import re
        return set(int(x) for x in re.findall(r'\d+', combo))

    def _make_prediction_key(self, bt: str, combo: str) -> str:
        """
        同じ予測を表す正規化キー。
        例: 2連単 "1-2" と 2連複 "1=2" は同じ予測（1,2が上位2着）。
        3連単 "1-2-3" は 2連単 "1-2" を包含する。
        """
        boats = sorted(self.boats_involved)
        return f"top{len(boats)}:" + ",".join(map(str, boats))

    def to_dict(self):
        return {
            "type": self.bet_type, "combo": self.combo,
            "prob": self.prob, "odds": self.odds, "ev": self.ev,
        }


class BetOptimizer:
    """
    ベット最適化器。
    入力: 全候補ベットのリスト
    出力: 最適なベットポートフォリオ（券種選択 + 配分）
    """

    def __init__(self, kelly_fraction=0.25, max_bet_ratio=0.20,
                 max_targets=6, min_bet_yen=100):
        self.kelly_fraction = kelly_fraction
        self.max_bet_ratio = max_bet_ratio
        self.max_targets = max_targets
        self.min_bet_yen = min_bet_yen

    def optimize(self, candidates: List[BetCandidate], bankroll: float) -> dict:
        """
        最適ベットポートフォリオを構築。

        Step 1: 同一予測の重複排除（最もEV効率の良い券種を残す）
        Step 2: EV降順でフィルタ
        Step 3: 相関考慮Kelly配分
        Step 4: 金額丸め + キャップ

        Returns: {
            "targets": list of bet dicts,
            "removed_duplicates": list,  # 排除された重複ベット
            "correlation_matrix": dict,  # ベット間の相関情報
        }
        """
        if not candidates:
            return {"targets": [], "removed_duplicates": [], "correlation_matrix": {}}

        # === Step 1: 重複排除 ===
        kept, removed = self._deduplicate(candidates)

        # === Step 2: EV降順ソート + トップN ===
        kept.sort(key=lambda x: x.ev, reverse=True)
        selected = kept[:self.max_targets * 2]  # 多めに残してStep 3で絞る

        # === Step 3: 相関考慮Kelly ===
        corr_matrix = self._compute_correlation(selected)
        allocated = self._correlated_kelly(selected, corr_matrix, bankroll)

        # === Step 4: 最終フィルタ（Kelly=0のものを除外）===
        final = [a for a in allocated if a["recommended_yen"] > 0]
        final = final[:self.max_targets]

        # 合計キャップ
        total = sum(t["recommended_yen"] for t in final)
        if total > bankroll and final:
            scale = bankroll / total
            for t in final:
                t["recommended_yen"] = max(
                    self.min_bet_yen,
                    round(t["recommended_yen"] * scale / 100) * 100
                )

        return {
            "targets": final,
            "removed_duplicates": [r.to_dict() for r in removed],
            "correlation_matrix": corr_matrix,
        }

    def _deduplicate(self, candidates: List[BetCandidate]):
        """
        同一予測を表す候補の中から、最もEV効率の良い券種だけを残す。
        
        ルール:
        - 同じboat setを含むベットはグループ化
        - 各グループ内で「EV / sqrt(1/prob)」（シャープ比的指標）が最大のものを残す
        - ただし、3連系は2連系の上位互換ではない（情報が異なる）ので別グループ
        """
        # グループ化キー: (boats_frozenset, n_boats)
        groups = defaultdict(list)
        for c in candidates:
            key = (frozenset(c.boats_involved), len(c.boats_involved))
            groups[key].append(c)

        kept = []
        removed = []

        for key, group in groups.items():
            if len(group) == 1:
                kept.append(group[0])
                continue

            # EV効率（シャープ比的: EV / 標準偏差）で比較
            # 標準偏差 ≈ sqrt(p * (1-p)) * odds
            best = None
            best_score = -1
            for c in group:
                std = math.sqrt(c.prob * (1 - c.prob)) * c.odds
                sharp = c.ev / max(std, 0.01)
                if sharp > best_score:
                    best_score = sharp
                    if best:
                        removed.append(best)
                    best = c
                else:
                    removed.append(c)

            if best:
                kept.append(best)

        return kept, removed

    def _compute_correlation(self, candidates: List[BetCandidate]) -> dict:
        """
        ベット間の相関を計算。
        2つのベットが共通する艇を含むほど相関が高い。
        
        相関の定義:
        - 共有する艇がない: 0.0
        - 1着艇が同じ: 0.8（非常に高い相関。1着が飛べば両方外れる）
        - 3着以内に同じ艇がいる: 0.3~0.5
        """
        n = len(candidates)
        corr = {}

        for i in range(n):
            for j in range(i + 1, n):
                ci, cj = candidates[i], candidates[j]
                bi, bj = ci.boats_involved, cj.boats_involved

                overlap = bi & bj
                if not overlap:
                    r = 0.0
                else:
                    # 1着艇の共有チェック
                    first_i = ci.combo.split('-')[0] if '-' in ci.combo else None
                    first_j = cj.combo.split('-')[0] if '-' in cj.combo else None

                    if first_i and first_j and first_i == first_j:
                        r = 0.80  # 1着艇共有 → 非常に高い相関
                    else:
                        # Jaccard係数ベース
                        jaccard = len(overlap) / len(bi | bj)
                        r = jaccard * 0.6

                corr[(i, j)] = r

        return corr

    def _correlated_kelly(self, candidates: List[BetCandidate],
                          corr: dict, bankroll: float) -> list:
        """
        相関を考慮したKelly配分。

        正確なMulti-Bet Kellyは凸最適化問題になるが、
        ここでは以下の近似を使う:
          1. 各ベットの独立Kelly fractionを計算
          2. 相関ペナルティで縮小: 他のベットとの最大相関が高いほどKellyを縮小
          3. Quarter Kellyを適用

        縮小式:
          adjusted_kelly = kelly_independent * (1 - max_correlation * 0.5)
        """
        results = []

        for i, c in enumerate(candidates):
            # 独立Kelly
            b = c.odds - 1.0
            if b > 0 and c.prob > 0:
                kf = max(0.0, (c.prob * b - (1 - c.prob)) / b)
            else:
                kf = 0.0

            # 相関ペナルティ
            max_corr = 0.0
            for j in range(len(candidates)):
                if i == j:
                    continue
                key = (min(i, j), max(i, j))
                r = corr.get(key, 0.0)
                max_corr = max(max_corr, r)

            # 相関が高いほどKellyを縮小
            corr_penalty = 1.0 - max_corr * 0.5
            adjusted_kf = kf * self.kelly_fraction * corr_penalty

            # 金額計算
            raw_yen = bankroll * min(adjusted_kf, self.max_bet_ratio)
            rec_yen = max(self.min_bet_yen, round(raw_yen / 100) * 100) if adjusted_kf > 0.001 else 0

            results.append({
                "type": c.bet_type,
                "combo": c.combo,
                "prob": c.prob,
                "odds": c.odds,
                "ev": c.ev,
                "kelly_full": kf,
                "kelly_adjusted": adjusted_kf,
                "kelly_pct": adjusted_kf * 100,
                "max_correlation": max_corr,
                "recommended_yen": rec_yen,
                "concentration": False,
            })

        return results


# ============================================================
# ユーティリティ: EVだけでなくシャープ比も考慮した選択
# ============================================================
def ev_efficiency_score(prob: float, odds: float) -> float:
    """
    EV効率スコア: 同じEVなら的中率が高い（=分散が小さい）方を優先。
    Score = EV / sqrt(variance_of_return)

    例: EV=2.0で確率50%の2倍配当 vs EV=2.0で確率5%の40倍配当
    前者のスコアが高い（安定している）
    """
    if prob <= 0 or odds <= 0:
        return 0
    ev = prob * odds
    variance = prob * (odds ** 2) - ev ** 2
    std = max(0.01, math.sqrt(max(0, variance)))
    return ev / std
