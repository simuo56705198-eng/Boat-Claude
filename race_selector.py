"""
race_selector.py — Race Suitability Scorer + Intra-Day Momentum
================================================================
機能:
  1. レースの「予測しやすさ」をスコアリング（0~100）
  2. 予測しにくいレースを自動見送り
  3. 当日の先行レース結果から水面コンディションを推定
  4. グレード（SG/G1/一般）による市場効率性推定
  5. 出目パターンの当日バイアス検知

使い方:
  scorer = RaceSuitabilityScorer()
  score = scorer.score(race_data)
  if score["tradeable"]:
      # 解析実行
  else:
      # 見送り
"""
import requests
import re
import logging
from datetime import datetime
from bs4 import BeautifulSoup
from typing import Dict, List, Optional
from collections import Counter

logger = logging.getLogger("rtpt.race_selector")

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

JCD_MAP = {
    "桐生": "01", "戸田": "02", "江戸川": "03", "平和島": "04", "多摩川": "05",
    "浜名湖": "06", "蒲郡": "07", "常滑": "08", "津": "09", "三国": "10",
    "びわこ": "11", "住之江": "12", "尼崎": "13", "鳴門": "14", "丸亀": "15",
    "児島": "16", "宮島": "17", "徳山": "18", "下関": "19", "若松": "20",
    "芦屋": "21", "福岡": "22", "唐津": "23", "大村": "24"
}

# グレードごとの市場効率性推定（高いほど市場が効率的＝エッジが少ない）
GRADE_EFFICIENCY = {
    "SG":  0.90,   # 最も効率的。プロ・メディアの分析が充実
    "G1":  0.80,
    "G2":  0.70,
    "G3":  0.60,
    "一般": 0.40,  # 最も非効率。素人が多く、エッジが大きい
    "ルーキー": 0.35,
}

# 適性スコアの最低ライン
MIN_SUITABILITY_SCORE = 40


# ============================================================
# 1. レース適性スコアリング
# ============================================================
class RaceSuitabilityScorer:
    """レースの「予測しやすさ」を0~100でスコアリング"""

    def score(self, race_data: dict, day_context: dict = None) -> dict:
        """
        race_data: 標準のレースデータ構造
        day_context: 当日の先行レース情報（IntraDayTrackerから取得）

        Returns: {
            "score": int (0~100),
            "tradeable": bool,
            "factors": dict,
            "recommendation": str,
        }
        """
        factors = {}
        total = 0
        max_possible = 0

        racelist = race_data.get("racelist", {})
        env = race_data.get("environment", {})
        odds_data = race_data.get("odds", {})

        # --- Factor 1: 選手層の明確さ (0~25) ---
        max_possible += 25
        classes = [racelist[str(i)].get("class", "") for i in range(1, 7)]
        a1_count = classes.count("A1")
        a2_count = classes.count("A2")
        b_count = classes.count("B1") + classes.count("B2")

        if a1_count == 1 and b_count >= 3:
            # A1が1人でB級が3人以上 → 予測しやすい
            class_score = 25
        elif a1_count == 1 and a2_count <= 2:
            class_score = 20
        elif a1_count == 2:
            # A1が2人 → やや予測しにくいが構造あり
            class_score = 15
        elif a1_count >= 3:
            # A1が3人以上 → 実力伯仲で予測困難
            class_score = 8
        elif b_count >= 5:
            # B級だらけ → カオス
            class_score = 5
        else:
            class_score = 12

        factors["class_clarity"] = class_score
        total += class_score

        # --- Factor 2: オッズの集中度 (0~20) ---
        max_possible += 20
        win_odds = odds_data.get("単勝", {})
        if win_odds and len(win_odds) == 6:
            probs = [1.0 / max(float(v), 1.0) for v in win_odds.values()]
            total_p = sum(probs)
            normalized = [p / total_p for p in probs]
            max_prob = max(normalized)

            if max_prob >= 0.45:
                # 本命が明確 → 予測しやすい
                odds_score = 20
            elif max_prob >= 0.30:
                odds_score = 15
            elif max_prob >= 0.20:
                odds_score = 10
            else:
                # 混戦 → 予測困難
                odds_score = 5
        else:
            odds_score = 0

        factors["odds_concentration"] = odds_score
        total += odds_score

        # --- Factor 3: 環境の安定性 (0~15) ---
        max_possible += 15
        wind = env.get("wind_speed", 0)
        wave = env.get("wave_height", 0)

        if wind <= 2 and wave <= 2:
            env_score = 15  # 穏やか → 実力通り
        elif wind <= 4 and wave <= 4:
            env_score = 10
        elif wind <= 6:
            env_score = 5
        else:
            env_score = 2  # 荒天 → カオス

        factors["env_stability"] = env_score
        total += env_score

        # --- Factor 4: 展示データの充実度 (0~15) ---
        max_possible += 15
        ex_count = sum(
            1 for i in range(1, 7)
            if racelist[str(i)].get("exhibition_time", 0) > 0
            and racelist[str(i)].get("start_exhibition_st")
        )
        if ex_count == 6:
            ex_score = 15
        elif ex_count >= 4:
            ex_score = 8
        else:
            ex_score = 2

        factors["exhibition_completeness"] = ex_score
        total += ex_score

        # --- Factor 5: 展示ST内のばらつき (0~10) ---
        max_possible += 10
        if ex_count == 6:
            sts = []
            for i in range(1, 7):
                st_str = str(racelist[str(i)].get("start_exhibition_st", "0.10"))
                try:
                    if "F" in st_str.upper():
                        sts.append(-0.05)
                    elif "L" in st_str.upper():
                        sts.append(0.25)
                    elif st_str.startswith("."):
                        sts.append(float("0" + st_str))
                    else:
                        sts.append(float(st_str))
                except ValueError:
                    sts.append(0.10)

            st_spread = max(sts) - min(sts)
            if st_spread >= 0.08:
                st_score = 10  # ST差が大きい → WallDecayが発生しやすい
            elif st_spread >= 0.04:
                st_score = 7
            else:
                st_score = 3  # ST差が小さい → αが発火しにくい
        else:
            st_score = 0

        factors["st_spread"] = st_score
        total += st_score

        # --- Factor 6: 当日モメンタム (0~15) ---
        max_possible += 15
        if day_context:
            momentum_score = self._momentum_score(day_context)
        else:
            momentum_score = 7  # 中立

        factors["day_momentum"] = momentum_score
        total += momentum_score

        # --- 最終スコア ---
        score = int(total / max_possible * 100)
        tradeable = score >= MIN_SUITABILITY_SCORE

        if score >= 70:
            rec = "🟢 高適性。自信を持って解析・投資可能。"
        elif score >= 50:
            rec = "🟡 中適性。通常の解析は可能だが、ベットサイズは控えめに。"
        elif score >= 40:
            rec = "🟠 低適性。αが発火しにくい構造。見送り推奨だが最低限の投資は可。"
        else:
            rec = "🔴 不適。予測困難なレース。見送り強く推奨。"

        return {
            "score": score,
            "tradeable": tradeable,
            "factors": factors,
            "recommendation": rec,
        }

    def _momentum_score(self, day_context: dict) -> int:
        """当日の先行レース結果からモメンタムスコアを算出"""
        patterns = day_context.get("course1_win_rate", 0.5)
        consistency = day_context.get("prediction_accuracy", 0.5)
        n_races = day_context.get("races_completed", 0)

        if n_races < 2:
            return 7  # データ不足→中立

        # モデルの当日的中率が高ければ高スコア
        if consistency >= 0.5:
            return 12
        elif consistency >= 0.3:
            return 8
        else:
            return 4


# ============================================================
# 2. 当日先行レース追跡
# ============================================================
class IntraDayTracker:
    """
    同一場の先行レース結果を追跡し、当日コンディションを推定。
    """

    def __init__(self):
        self.results = {}  # {venue: [{rno, 1st, 2nd, 3rd, course1_won}, ...]}

    def fetch_completed_races(self, date_str: str, venue: str) -> dict:
        """
        当日の完了済みレース結果を取得。
        Returns: day_context dict
        """
        jcd = JCD_MAP.get(venue)
        if not jcd:
            return self._empty_context()

        session = requests.Session()
        session.headers.update(HEADERS)

        completed = []
        for rno in range(1, 13):
            url = f"https://www.boatrace.jp/owpc/pc/race/raceresult?rno={rno}&jcd={jcd}&hd={date_str}"
            try:
                res = session.get(url, timeout=8)
                if res.status_code != 200:
                    break
                res.encoding = 'utf-8'
                soup = BeautifulSoup(res.text, 'html.parser')

                # 結果テーブルがあるか確認
                result_table = soup.select_one('.is-w495')
                if not result_table:
                    break  # このレース以降は未完了

                rows = result_table.select('tbody tr')
                first_boat = 0
                for row in rows:
                    tds = row.find_all('td')
                    if len(tds) >= 2 and tds[0].text.strip() == '1':
                        m = re.search(r'[1-6]', tds[1].text)
                        if m:
                            first_boat = int(m.group())
                            break

                if first_boat > 0:
                    completed.append({
                        "rno": rno,
                        "1st": first_boat,
                        "course1_won": first_boat == 1,  # 1コース≈1号艇（簡略）
                    })

            except Exception:
                break

        self.results[venue] = completed
        return self._build_context(completed)

    def _build_context(self, completed: list) -> dict:
        if not completed:
            return self._empty_context()

        n = len(completed)
        c1_wins = sum(1 for r in completed if r["course1_won"])
        c1_rate = c1_wins / n

        # 直近3レースの傾向（より最新の情報を重視）
        recent = completed[-3:] if len(completed) >= 3 else completed
        recent_c1 = sum(1 for r in recent if r["course1_won"]) / len(recent)

        # 1着コースの偏り
        first_boats = [r["1st"] for r in completed]
        most_common = Counter(first_boats).most_common(1)
        dominant_course = most_common[0][0] if most_common else 1
        dominant_rate = most_common[0][1] / n if most_common else 0

        return {
            "races_completed": n,
            "course1_win_rate": c1_rate,
            "recent_course1_rate": recent_c1,
            "dominant_course": dominant_course,
            "dominant_rate": dominant_rate,
            "prediction_accuracy": 0.5,  # 初期値（実績データがあれば更新）
            "trend": "イン有利" if c1_rate >= 0.6 else "荒れ傾向" if c1_rate <= 0.3 else "平均的",
        }

    def _empty_context(self) -> dict:
        return {
            "races_completed": 0,
            "course1_win_rate": 0.5,
            "recent_course1_rate": 0.5,
            "dominant_course": 1,
            "dominant_rate": 0.0,
            "prediction_accuracy": 0.5,
            "trend": "データなし",
        }


# ============================================================
# 3. グレード推定
# ============================================================
class GradeEstimator:
    """
    レースのグレードを推定し、市場効率性を返す。
    boatrace.jpのレース名からSG/G1/G2/G3/一般を判定。
    """

    SG_KEYWORDS = ["グランプリ", "クラシック", "オールスター", "メモリアル", "ダービー", "チャレンジカップ"]
    G1_KEYWORDS = ["周年記念", "高松宮記念", "ダイヤモンド", "クイーンズ"]
    G2_KEYWORDS = ["モーターボート大賞", "レディースチャレンジ"]
    G3_KEYWORDS = ["企業杯", "マスターズ"]

    def estimate(self, race_html: str = "", venue: str = "") -> dict:
        """
        Returns: {
            "grade": str,
            "market_efficiency": float (0~1),
            "edge_potential": str,
        }
        """
        # HTMLからレース名を抽出する場合
        grade = "一般"  # デフォルト
        if race_html:
            for kw in self.SG_KEYWORDS:
                if kw in race_html:
                    grade = "SG"
                    break
            if grade == "一般":
                for kw in self.G1_KEYWORDS:
                    if kw in race_html:
                        grade = "G1"
                        break
            if grade == "一般":
                for kw in self.G2_KEYWORDS:
                    if kw in race_html:
                        grade = "G2"
                        break
            if grade == "一般":
                for kw in self.G3_KEYWORDS:
                    if kw in race_html:
                        grade = "G3"
                        break

        efficiency = GRADE_EFFICIENCY.get(grade, 0.50)

        if efficiency <= 0.45:
            edge = "🟢 高い（市場非効率。αが活きやすい）"
        elif efficiency <= 0.65:
            edge = "🟡 中程度"
        else:
            edge = "🔴 低い（市場効率的。αが活きにくい）"

        return {
            "grade": grade,
            "market_efficiency": efficiency,
            "edge_potential": edge,
        }


# ============================================================
# 4. 統合: 賭けるべきレースかの最終判定
# ============================================================
class RaceFilter:
    """全評価を統合して「このレースに賭けるべきか」を最終判定"""

    def __init__(self):
        self.suitability = RaceSuitabilityScorer()
        self.tracker = IntraDayTracker()
        self.grade_estimator = GradeEstimator()

    def should_bet(self, race_data: dict, date_str: str = None,
                   venue: str = None, racelist_html: str = "") -> dict:
        """
        Returns: {
            "should_bet": bool,
            "confidence": float (0~1),
            "suitability": dict,
            "day_context": dict,
            "grade": dict,
            "reason": str,
        }
        """
        meta = race_data.get("metadata", {})
        ds = date_str or meta.get("date", "")
        vn = venue or meta.get("stadium", "")

        # 当日コンテキスト取得
        day_ctx = self.tracker.fetch_completed_races(ds, vn) if ds and vn else None

        # 適性スコア
        suit = self.suitability.score(race_data, day_ctx)

        # グレード
        grade = self.grade_estimator.estimate(racelist_html, vn)

        # 統合判定
        # 適性スコア × (1 - 市場効率性) でエッジ期待値を算出
        edge_expectation = (suit["score"] / 100) * (1 - grade["market_efficiency"])

        should = suit["tradeable"] and edge_expectation >= 0.15
        confidence = min(1.0, edge_expectation * 2)

        if should:
            reason = f"✅ 投資推奨（適性{suit['score']}点, {grade['grade']}, エッジ期待{edge_expectation:.2f}）"
        elif suit["score"] >= MIN_SUITABILITY_SCORE:
            reason = f"⚠️ 適性は十分だがグレードが高く市場効率的（{grade['grade']}）。減額推奨。"
            should = True  # 減額で投資
            confidence *= 0.6
        else:
            reason = f"🛑 見送り推奨（適性{suit['score']}点）"

        return {
            "should_bet": should,
            "confidence": round(confidence, 2),
            "suitability": suit,
            "day_context": day_ctx,
            "grade": grade,
            "reason": reason,
        }


# ============================================================
# CLI
# ============================================================
if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "day_check":
        # 当日の全先行レース結果を表示
        ds = sys.argv[2] if len(sys.argv) > 2 else datetime.now().strftime("%Y%m%d")
        vn = sys.argv[3] if len(sys.argv) > 3 else "住之江"
        tracker = IntraDayTracker()
        ctx = tracker.fetch_completed_races(ds, vn)
        import json
        print(json.dumps(ctx, ensure_ascii=False, indent=2))
    else:
        print("Usage:")
        print("  python race_selector.py day_check [date] [venue]")
        print("  例: python race_selector.py day_check 20260309 住之江")
