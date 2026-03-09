"""
scenario_model.py — Scenario-Based Finishing Order Probability Model
=====================================================================
Harvilleモデルの根本的な欠陥を解決する。

基本思想:
  競艇の着順は「展開パターン」（逃げ/差し/まくり/まくり差し）が
  まず決まり、その展開に条件付けられて各艇の着順が決定される。
  これはHarvilleの「独立抽選」モデルとは根本的に異なる。

手順:
  1. 各コースの「決まり手確率」を場データから取得
  2. 各展開パターンごとの条件付き着順確率を定義
  3. 全パターンを確率加重で合算 → 最終着順確率

例: 住之江で1コースが逃げる確率65%、2コースが差す確率15%...
  → 「1コース逃げ」展開では 2着=2コース差し:55%, 2着=3コースまくり差し:20%, ...
  → 「3コースまくり」展開では 2着=4コースまくり差し:40%, 2着=1コース:25%, ...
  → 全展開の加重合計が最終確率
"""
import itertools
from typing import Dict, Tuple, List

# ============================================================
# 場×コース別 決まり手分布（実データベース）
# ============================================================
# format: {venue: {course: {kimarite: probability}}}
# kimarite: "nigeshi"(逃げ), "sashi"(差し), "makuri"(まくり),
#           "makurizashi"(まくり差し), "nuki"(抜き), "megumare"(恵まれ)
#
# これは boatrace.jp の「コース別成績」から取得できる公開データ。
# 以下は主要場の代表値。実運用では動的にスクレイピングすべき。

DEFAULT_KIMARITE = {
    1: {"nigeshi": 0.92, "sashi": 0.0, "makuri": 0.0, "makurizashi": 0.0, "nuki": 0.05, "megumare": 0.03},
    2: {"nigeshi": 0.0, "sashi": 0.62, "makuri": 0.22, "makurizashi": 0.0, "nuki": 0.10, "megumare": 0.06},
    3: {"nigeshi": 0.0, "sashi": 0.12, "makuri": 0.38, "makurizashi": 0.35, "nuki": 0.10, "megumare": 0.05},
    4: {"nigeshi": 0.0, "sashi": 0.20, "makuri": 0.30, "makurizashi": 0.38, "nuki": 0.08, "megumare": 0.04},
    5: {"nigeshi": 0.0, "sashi": 0.08, "makuri": 0.25, "makurizashi": 0.45, "nuki": 0.15, "megumare": 0.07},
    6: {"nigeshi": 0.0, "sashi": 0.10, "makuri": 0.22, "makurizashi": 0.40, "nuki": 0.18, "megumare": 0.10},
}

# 場ごとの上書き（荒れる場はまくり系の確率を上げる）
VENUE_KIMARITE_OVERRIDE = {
    "戸田": {
        1: {"nigeshi": 0.75, "sashi": 0.0, "makuri": 0.0, "makurizashi": 0.0, "nuki": 0.15, "megumare": 0.10},
        3: {"nigeshi": 0.0, "sashi": 0.10, "makuri": 0.45, "makurizashi": 0.30, "nuki": 0.10, "megumare": 0.05},
    },
    "江戸川": {
        1: {"nigeshi": 0.70, "sashi": 0.0, "makuri": 0.0, "makurizashi": 0.0, "nuki": 0.18, "megumare": 0.12},
        4: {"nigeshi": 0.0, "sashi": 0.18, "makuri": 0.35, "makurizashi": 0.32, "nuki": 0.08, "megumare": 0.07},
    },
    "大村": {
        1: {"nigeshi": 0.96, "sashi": 0.0, "makuri": 0.0, "makurizashi": 0.0, "nuki": 0.02, "megumare": 0.02},
    },
    "住之江": {
        1: {"nigeshi": 0.94, "sashi": 0.0, "makuri": 0.0, "makurizashi": 0.0, "nuki": 0.04, "megumare": 0.02},
    },
    "平和島": {
        1: {"nigeshi": 0.78, "sashi": 0.0, "makuri": 0.0, "makurizashi": 0.0, "nuki": 0.12, "megumare": 0.10},
        6: {"nigeshi": 0.0, "sashi": 0.08, "makuri": 0.28, "makurizashi": 0.35, "nuki": 0.18, "megumare": 0.11},
    },
}


# ============================================================
# 展開パターンごとの条件付き2着・3着確率
# ============================================================
# key: (1着コース, 決まり手)
# value: {2着コース: probability} — 正規化前の重み
#
# 物理的根拠:
# - 逃げ: インが先行 → 2着は差し（2コース）が最も多い
# - 差し: 2コースが差す → 1コースは3着以下に沈む or 2着に残る
# - まくり: 外から包む → インは巻き込まれて着外。まくった艇の内側が2着
# - まくり差し: 外から内を差す → まくった艇とインが2着争い

CONDITIONAL_2ND_WEIGHTS = {
    # 1コース逃げ → 2着は2コースの差しが多い
    (1, "nigeshi"): {2: 0.45, 3: 0.18, 4: 0.20, 5: 0.10, 6: 0.07},
    # 2コース差し → 1コースは2着に粘ることも、流れて3コースが来ることも
    (2, "sashi"):   {1: 0.40, 3: 0.20, 4: 0.22, 5: 0.12, 6: 0.06},
    # 2コースまくり → インは沈む。3コースが差しで2着
    (2, "makuri"):  {3: 0.30, 4: 0.28, 1: 0.15, 5: 0.18, 6: 0.09},
    # 3コースまくり → 2コースとインは巻き込まれる。4コースが差しで2着
    (3, "makuri"):  {4: 0.35, 5: 0.22, 1: 0.10, 2: 0.15, 6: 0.18},
    # 3コースまくり差し → 1コースの外を差す。1コースは2着に残りやすい
    (3, "makurizashi"): {1: 0.30, 2: 0.15, 4: 0.28, 5: 0.18, 6: 0.09},
    # 4コースまくり → 内3艇を飲み込む。5コースが流れて2着
    (4, "makuri"):  {5: 0.28, 3: 0.15, 6: 0.22, 1: 0.12, 2: 0.23},
    # 4コースまくり差し → 3コースの外を差す。1-2コースは残りうる
    (4, "makurizashi"): {1: 0.22, 2: 0.18, 3: 0.15, 5: 0.28, 6: 0.17},
    # 4コース差し → インが逃げかけて4コースが差す
    (4, "sashi"):   {1: 0.35, 2: 0.20, 3: 0.15, 5: 0.18, 6: 0.12},
    # 5コースまくり
    (5, "makuri"):  {6: 0.28, 4: 0.25, 1: 0.10, 2: 0.12, 3: 0.25},
    # 5コースまくり差し
    (5, "makurizashi"): {1: 0.18, 4: 0.22, 6: 0.25, 2: 0.15, 3: 0.20},
    # 6コースまくり
    (6, "makuri"):  {5: 0.30, 4: 0.25, 1: 0.08, 2: 0.12, 3: 0.25},
    # 6コースまくり差し
    (6, "makurizashi"): {5: 0.25, 1: 0.15, 4: 0.25, 2: 0.15, 3: 0.20},
}

# 3着の条件付き確率（1着・2着が確定した後の残りの中で）
# 簡略化: 1着・2着を除いた残りの実力比で按分（Harville的だが3着以降は影響小さい）


class ScenarioModel:
    """展開パターンベースの着順確率モデル"""

    def __init__(self, venue: str = ""):
        self.venue = venue
        self.kimarite = self._load_kimarite(venue)

    def _load_kimarite(self, venue: str) -> dict:
        """場の決まり手分布をロード"""
        base = {c: dict(k) for c, k in DEFAULT_KIMARITE.items()}
        overrides = VENUE_KIMARITE_OVERRIDE.get(venue, {})
        for course, km in overrides.items():
            base[course] = dict(km)
        return base

    def compute_trifecta_probs(
        self,
        win_probs: Dict[int, float],
        course_to_boat: Dict[int, int],
    ) -> Dict[Tuple[int, int, int], float]:
        """
        展開パターンモデルで120通りの3連単確率を計算。

        Args:
            win_probs: {boat_no: 1着確率} (α適用済み)
            course_to_boat: {course: boat_no} (展示進入コース)

        Returns:
            {(1st_boat, 2nd_boat, 3rd_boat): probability}
        """
        if len(course_to_boat) != 6:
            # コース情報がない場合はHarvilleにフォールバック
            return self._harville_fallback(win_probs)

        boat_to_course = {v: k for k, v in course_to_boat.items()}
        result = {}

        # 各コース × 各決まり手のシナリオを列挙
        for winner_course in range(1, 7):
            winner_boat = course_to_boat.get(winner_course)
            if not winner_boat:
                continue

            for kimarite, km_prob in self.kimarite.get(winner_course, {}).items():
                if km_prob <= 0.001:
                    continue

                # このシナリオの発生確率 = 選手の実力 × 決まり手確率
                scenario_prob = win_probs.get(winner_boat, 1/6) * km_prob

                # 2着の条件付き確率
                second_weights = CONDITIONAL_2ND_WEIGHTS.get(
                    (winner_course, kimarite)
                )
                if not second_weights:
                    # デフォルト: 残りの実力比
                    second_weights = {
                        c: win_probs.get(course_to_boat.get(c, 0), 0.1)
                        for c in range(1, 7) if c != winner_course
                    }

                # 2着の正規化
                total_2nd = sum(
                    second_weights.get(c, 0) for c in range(1, 7)
                    if c != winner_course
                )
                if total_2nd <= 0:
                    continue

                for second_course, sw in second_weights.items():
                    if second_course == winner_course:
                        continue
                    second_boat = course_to_boat.get(second_course)
                    if not second_boat:
                        continue

                    p_2nd = sw / total_2nd

                    # 3着: 残りの艇の実力比（Harville的簡略化）
                    remaining = {
                        c: win_probs.get(course_to_boat.get(c, 0), 0.1)
                        for c in range(1, 7)
                        if c != winner_course and c != second_course
                    }
                    total_3rd = sum(remaining.values())
                    if total_3rd <= 0:
                        continue

                    for third_course, tw in remaining.items():
                        third_boat = course_to_boat.get(third_course)
                        if not third_boat:
                            continue

                        p_3rd = tw / total_3rd
                        tri_prob = scenario_prob * p_2nd * p_3rd

                        key = (winner_boat, second_boat, third_boat)
                        result[key] = result.get(key, 0) + tri_prob

        # 正規化（合計が1.0になるように）
        total = sum(result.values())
        if total > 0:
            result = {k: v / total for k, v in result.items()}

        return result

    def _harville_fallback(self, win_probs: Dict[int, float]) -> dict:
        """コース情報がない場合のHarvilleフォールバック"""
        probs = {}
        for perm in itertools.permutations([1, 2, 3, 4, 5, 6], 3):
            f, s, t = perm
            p1 = win_probs.get(f, 1/6)
            rem1 = {k: v for k, v in win_probs.items() if k != f}
            t1 = sum(rem1.values())
            p2 = (rem1.get(s, 0) / t1) if t1 > 0 else 0
            rem2 = {k: v for k, v in rem1.items() if k != s}
            t2 = sum(rem2.values())
            p3 = (rem2.get(t, 0) / t2) if t2 > 0 else 0
            probs[perm] = p1 * p2 * p3
        return probs

    def compute_exacta_probs(
        self,
        trifecta_probs: Dict[Tuple[int, int, int], float]
    ) -> Dict[Tuple[int, int], float]:
        """3連単確率から2連単確率を導出"""
        result = {}
        for (f, s, t), p in trifecta_probs.items():
            key = (f, s)
            result[key] = result.get(key, 0) + p
        return result

    def compute_quinella_probs(
        self,
        trifecta_probs: Dict[Tuple[int, int, int], float]
    ) -> Dict[Tuple[int, int], float]:
        """3連単確率から2連複確率を導出"""
        result = {}
        for (f, s, t), p in trifecta_probs.items():
            key = tuple(sorted([f, s]))
            result[key] = result.get(key, 0) + p
        return result

    def compute_wide_probs(
        self,
        trifecta_probs: Dict[Tuple[int, int, int], float]
    ) -> Dict[Tuple[int, int], float]:
        """3連単確率から拡連複確率を導出"""
        result = {}
        for (f, s, t), p in trifecta_probs.items():
            for pair in [(f, s), (f, t), (s, t)]:
                key = tuple(sorted(pair))
                result[key] = result.get(key, 0) + p
        return result


# ============================================================
# テスト用
# ============================================================
if __name__ == "__main__":
    model = ScenarioModel(venue="住之江")

    # テスト用の確率
    win_probs = {1: 0.35, 2: 0.18, 3: 0.12, 4: 0.20, 5: 0.08, 6: 0.07}
    c2b = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6}  # 枠なり

    tri = model.compute_trifecta_probs(win_probs, c2b)

    # Top10表示
    sorted_tri = sorted(tri.items(), key=lambda x: x[1], reverse=True)[:10]
    print("=== Top 10 Trifecta ===")
    for (f, s, t), p in sorted_tri:
        print(f"  {f}-{s}-{t}: {p*100:.2f}%")

    # 合計チェック
    total = sum(tri.values())
    print(f"\n合計: {total:.4f}")

    # 2連単
    exacta = model.compute_exacta_probs(tri)
    sorted_ex = sorted(exacta.items(), key=lambda x: x[1], reverse=True)[:5]
    print("\n=== Top 5 Exacta ===")
    for (f, s), p in sorted_ex:
        print(f"  {f}-{s}: {p*100:.2f}%")
