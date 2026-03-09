"""
recent_form.py — Recent Form Scraper + Motor Session Performance
=================================================================
問題47: モーター2連率は累積値で直近の調子を反映しない
問題48: 全国勝率もタイムディケイ問題がある

解決:
  1. 選手の直近10走成績をスクレイピング（着順・ST・コース）
  2. 同節（同開催）のモーター成績を取得
  3. 直近成績からフォーム指数（上昇/安定/下降）を算出
  4. αエンジンに注入するための標準化インターフェース

データソース:
  - 選手直近成績: boatrace.jp/owpc/pc/data/racersearch/profile?toession={登録番号}
  - 選手節間成績: boatrace.jp/owpc/pc/race/raceresult から各R結果
  - モーター節間: beforeinfo の展示タイム推移から推定
"""
import requests
import re
import time
import logging
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
from typing import Dict, List, Optional, Tuple
from collections import defaultdict

logger = logging.getLogger("rtpt.recent_form")

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
BASE_URL = "https://www.boatrace.jp/owpc/pc"

JCD_MAP = {
    "桐生": "01", "戸田": "02", "江戸川": "03", "平和島": "04", "多摩川": "05",
    "浜名湖": "06", "蒲郡": "07", "常滑": "08", "津": "09", "三国": "10",
    "びわこ": "11", "住之江": "12", "尼崎": "13", "鳴門": "14", "丸亀": "15",
    "児島": "16", "宮島": "17", "徳山": "18", "下関": "19", "若松": "20",
    "芦屋": "21", "福岡": "22", "唐津": "23", "大村": "24"
}


# ============================================================
# 1. 選手の直近走成績
# ============================================================
class RacerRecentForm:
    """
    選手の直近10走を取得し、フォーム指数を算出。

    フォーム指数:
      直近5走の平均着順 vs 直近6-10走の平均着順 を比較。
      - 改善中 → positive form
      - 悪化中 → negative form
      - 安定 → neutral
    """

    def fetch_racer_results(self, racer_no: str, session=None) -> dict:
        """
        選手の直近成績ページをスクレイピング。
        boatrace.jpの選手検索→成績ページからデータ取得。

        Returns: {
            "racer_no": str,
            "recent_10": [{race_date, venue, rno, course, st_time, rank}, ...],
            "form_index": float,  # -1.0(悪化) ~ +1.0(改善)
            "recent_avg_rank": float,
            "recent_avg_st": float,
            "trend": str,  # "上昇", "安定", "下降"
        }
        """
        s = session or requests.Session()
        s.headers.update(HEADERS)

        # 選手プロフィール/成績ページ
        url = f"{BASE_URL}/data/racersearch/profile?toban={racer_no}"
        try:
            res = s.get(url, timeout=10)
            res.raise_for_status()
            res.encoding = 'utf-8'
        except Exception as e:
            logger.warning(f"選手{racer_no}の成績取得失敗: {e}")
            return self._empty_result(racer_no)

        soup = BeautifulSoup(res.text, 'html.parser')
        races = self._parse_recent_races(soup)

        if not races:
            return self._empty_result(racer_no)

        return self._compute_form(racer_no, races)

    def _parse_recent_races(self, soup) -> List[dict]:
        """直近成績テーブルをパース"""
        races = []
        # boatrace.jpの選手成績テーブルを探す
        tables = soup.select('table.is-w748')
        if not tables:
            tables = soup.select('.table1 table')

        for table in tables:
            rows = table.select('tbody tr')
            for row in rows:
                tds = row.find_all('td')
                if len(tds) < 6:
                    continue
                try:
                    race = {
                        "date": tds[0].text.strip(),
                        "venue": tds[1].text.strip() if len(tds) > 1 else "",
                        "rank": self._parse_rank(tds[3].text.strip() if len(tds) > 3 else ""),
                        "course": self._parse_int(tds[2].text.strip() if len(tds) > 2 else "0"),
                        "st_time": self._parse_float(tds[4].text.strip() if len(tds) > 4 else "0.15"),
                    }
                    if race["rank"] > 0:
                        races.append(race)
                except (ValueError, IndexError):
                    continue

            if races:
                break  # 最初の成績テーブルが見つかったら終了

        return races[:10]  # 直近10走

    def _parse_rank(self, text: str) -> int:
        """着順テキストをパース。"1" → 1, "転" → 7, "落" → 7, "F" → 7"""
        text = text.strip()
        if text.isdigit():
            return int(text)
        if text in ("転", "落", "Ｆ", "F", "欠", "失"):
            return 7  # 着外扱い
        m = re.search(r'\d+', text)
        return int(m.group()) if m else 0

    def _parse_int(self, text: str) -> int:
        m = re.search(r'\d+', text)
        return int(m.group()) if m else 0

    def _parse_float(self, text: str) -> float:
        m = re.search(r'[\d.]+', text)
        return float(m.group()) if m else 0.15

    def _compute_form(self, racer_no: str, races: List[dict]) -> dict:
        """フォーム指数を計算"""
        n = len(races)
        ranks = [r["rank"] for r in races]
        sts = [r["st_time"] for r in races if r["st_time"] > 0]

        # 直近5走 vs 前5走
        recent_5 = ranks[:5] if n >= 5 else ranks
        older_5 = ranks[5:10] if n >= 10 else ranks[len(recent_5):]

        avg_recent = sum(recent_5) / max(len(recent_5), 1)
        avg_older = sum(older_5) / max(len(older_5), 1) if older_5 else avg_recent

        # フォーム指数: 負なら改善（着順が下がった=良くなった）
        # スケーリング: 着順差1.0あたり指数0.33
        raw_form = (avg_older - avg_recent) / max(abs(avg_older), 1)
        form_index = max(-1.0, min(1.0, raw_form))

        # トレンド判定
        if form_index > 0.15:
            trend = "上昇"
        elif form_index < -0.15:
            trend = "下降"
        else:
            trend = "安定"

        # 直近1着率
        first_count = sum(1 for r in ranks if r == 1)
        first_rate = first_count / max(n, 1)

        # 直近連対率（2着以内）
        top2_count = sum(1 for r in ranks if r <= 2)
        top2_rate = top2_count / max(n, 1)

        return {
            "racer_no": racer_no,
            "recent_10": races,
            "form_index": round(form_index, 3),
            "recent_avg_rank": round(avg_recent, 2),
            "recent_avg_st": round(sum(sts) / max(len(sts), 1), 3) if sts else 0.15,
            "recent_1st_rate": round(first_rate, 3),
            "recent_top2_rate": round(top2_rate, 3),
            "trend": trend,
            "n_races": n,
        }

    def _empty_result(self, racer_no: str) -> dict:
        return {
            "racer_no": racer_no, "recent_10": [],
            "form_index": 0.0, "recent_avg_rank": 3.5,
            "recent_avg_st": 0.15, "recent_1st_rate": 0.167,
            "recent_top2_rate": 0.333, "trend": "データなし", "n_races": 0,
        }


# ============================================================
# 2. 同節（同開催）成績
# ============================================================
class SessionPerformance:
    """
    今節（同じ開催）の成績を追跡。
    日を重ねるごとにモーターの調子・選手の水面適性が見えてくる。
    """

    def fetch_session_results(self, date_str: str, venue: str,
                               racelist: dict, session=None) -> Dict[str, dict]:
        """
        今節の各選手の成績を取得。
        同場・同節の過去日の結果を遡って取得する。

        Returns: {
            boat_no: {
                "session_races": int,
                "session_avg_rank": float,
                "session_avg_st": float,
                "session_trend": str,
                "day_results": [{day, rno, rank, st, course}, ...]
            }
        }
        """
        s = session or requests.Session()
        s.headers.update(HEADERS)
        jcd = JCD_MAP.get(venue)
        if not jcd:
            return {}

        # 今節の日程を推定（最大7日前まで遡る）
        results_by_boat = defaultdict(list)
        target_date = datetime.strptime(date_str, "%Y%m%d")

        # 選手名→ボート番号のマッピング
        name_to_boat = {}
        for bn, data in racelist.items():
            name = data.get("name", "").strip()
            if name:
                name_to_boat[name] = bn

        for days_back in range(1, 8):  # 最大7日遡る
            check_date = target_date - timedelta(days=days_back)
            check_str = check_date.strftime("%Y%m%d")

            for rno in range(1, 13):
                url = (f"{BASE_URL}/race/raceresult?"
                       f"rno={rno}&jcd={jcd}&hd={check_str}")
                try:
                    res = s.get(url, timeout=8)
                    if res.status_code != 200:
                        continue
                    res.encoding = 'utf-8'
                    soup = BeautifulSoup(res.text, 'html.parser')

                    # 結果テーブルを探す
                    result_table = soup.select_one('.is-w495')
                    if not result_table:
                        continue  # このレースは未開催 or 別場

                    rows = result_table.select('tbody tr')
                    for row in rows:
                        tds = row.find_all('td')
                        if len(tds) < 4:
                            continue
                        rank_text = tds[0].text.strip()
                        # 選手名でマッチング
                        name_el = row.select_one('.is-fs14, .is-fBold')
                        if not name_el:
                            continue
                        name = name_el.text.strip().replace('\u3000', ' ')
                        bn = name_to_boat.get(name)
                        if not bn:
                            continue

                        rank = int(rank_text) if rank_text.isdigit() else 7
                        results_by_boat[bn].append({
                            "day": check_str,
                            "rno": rno,
                            "rank": rank,
                        })

                except Exception:
                    continue

                time.sleep(0.2)  # 負荷軽減

            # 1日でも結果があれば同節と判断
            if any(results_by_boat.values()):
                # ただし、結果が見つかった日から連続していなければ別節
                pass

        # 集計
        output = {}
        for bn, results in results_by_boat.items():
            ranks = [r["rank"] for r in results]
            n = len(ranks)
            output[bn] = {
                "session_races": n,
                "session_avg_rank": round(sum(ranks) / max(n, 1), 2),
                "session_trend": self._session_trend(ranks),
                "day_results": results,
            }

        return output

    def _session_trend(self, ranks: List[int]) -> str:
        """節内の着順推移からトレンドを判定"""
        if len(ranks) < 2:
            return "データ不足"
        first_half = ranks[:len(ranks)//2]
        second_half = ranks[len(ranks)//2:]
        avg_first = sum(first_half) / len(first_half)
        avg_second = sum(second_half) / len(second_half)
        diff = avg_first - avg_second
        if diff > 0.5:
            return "上昇（後半改善）"
        elif diff < -0.5:
            return "下降（後半悪化）"
        return "安定"


# ============================================================
# 3. モーター節間パフォーマンス推定
# ============================================================
class MotorSessionEstimator:
    """
    同節の展示タイム推移からモーターの現在の調子を推定。

    考え方:
    - 初日の展示タイムと今日の展示タイムを比較
    - 整備の効果が出ていれば展示タイムが改善
    - 逆に悪化していればモーター不調のサイン
    """

    def estimate_motor_form(self, boat_no: str, current_et: float,
                             session_ets: List[float]) -> dict:
        """
        Returns: {
            "motor_form": float,  # -1.0(悪化) ~ +1.0(改善)
            "et_trend": str,
            "et_improvement": float,  # 秒単位の改善量（負=改善）
        }
        """
        if not session_ets or current_et <= 0:
            return {"motor_form": 0.0, "et_trend": "データなし", "et_improvement": 0.0}

        avg_prev = sum(session_ets) / len(session_ets)
        improvement = avg_prev - current_et  # 正なら改善（タイムが縮んだ）

        # 0.03秒の改善で form = +0.5 程度
        form = max(-1.0, min(1.0, improvement / 0.06))

        if form > 0.2:
            trend = "改善（整備効果あり）"
        elif form < -0.2:
            trend = "悪化（モーター不調）"
        else:
            trend = "安定"

        return {
            "motor_form": round(form, 3),
            "et_trend": trend,
            "et_improvement": round(improvement, 3),
        }


# ============================================================
# 4. 統合: レースデータへの注入
# ============================================================
class RecentFormInjector:
    """
    直近走データ・節間データをrace_dataに注入し、
    rtpt_engine.pyのα計算で使えるようにする。
    """

    def __init__(self):
        self.racer_form = RacerRecentForm()
        self.session_perf = SessionPerformance()
        self.motor_est = MotorSessionEstimator()

    def inject(self, race_data: dict, fetch_session: bool = True) -> dict:
        """
        race_dataの各選手にフォームデータを追加。

        追加されるキー:
          racelist[bn]["form_index"]     # -1.0~+1.0
          racelist[bn]["form_trend"]     # "上昇"/"安定"/"下降"
          racelist[bn]["recent_avg_rank"]
          racelist[bn]["recent_avg_st"]
          racelist[bn]["session_avg_rank"]
          racelist[bn]["session_trend"]
        """
        racelist = race_data.get("racelist", {})
        meta = race_data.get("metadata", {})
        venue = meta.get("stadium", "")
        date_str = meta.get("date", "")

        session = requests.Session()
        session.headers.update(HEADERS)

        # 直近走データ取得（登録番号が必要だが、racelistには名前しかない場合がある）
        # 名前ベースで検索するか、登録番号があればそれを使う
        for bn, data in racelist.items():
            racer_no = data.get("racer_no", "")
            if racer_no:
                form = self.racer_form.fetch_racer_results(racer_no, session)
                data["form_index"] = form["form_index"]
                data["form_trend"] = form["trend"]
                data["recent_avg_rank"] = form["recent_avg_rank"]
                data["recent_avg_st"] = form["recent_avg_st"]
                data["recent_1st_rate"] = form["recent_1st_rate"]
                data["recent_top2_rate"] = form["recent_top2_rate"]
                time.sleep(0.3)
            else:
                # 登録番号なし → デフォルト値
                data["form_index"] = 0.0
                data["form_trend"] = "データなし"
                data["recent_avg_rank"] = 3.5
                data["recent_avg_st"] = 0.15

        # 節間成績
        if fetch_session and venue and date_str:
            try:
                sess_data = self.session_perf.fetch_session_results(
                    date_str, venue, racelist, session
                )
                for bn, perf in sess_data.items():
                    if bn in racelist:
                        racelist[bn]["session_avg_rank"] = perf["session_avg_rank"]
                        racelist[bn]["session_trend"] = perf["session_trend"]
                        racelist[bn]["session_races"] = perf["session_races"]
            except Exception as e:
                logger.warning(f"節間成績取得失敗: {e}")

        return race_data

    def compute_form_alpha(self, racelist: dict) -> Dict[int, Tuple[float, str]]:
        """
        フォームデータからα補正値を算出。

        Returns: {boat_no: (alpha_multiplier, reason_string)}
        """
        result = {}
        for bn_str, data in racelist.items():
            bn = int(bn_str)
            form = data.get("form_index", 0.0)
            sess_rank = data.get("session_avg_rank", 3.5)

            adjustments = []

            # 直近フォーム補正
            if abs(form) > 0.2:
                # form > 0 → 好調 → α up
                mult = 1.0 + form * 0.10  # form=1.0で+10%、form=-1.0で-10%
                mult = max(0.90, min(1.10, mult))
                adjustments.append(mult)
                reason = f"Form({form:+.2f},{data.get('form_trend','')})"

            # 節間成績補正
            sess_races = data.get("session_races", 0)
            if sess_races >= 2:
                # 節平均着順が良ければ（3.0以下）α up
                sess_adj = 1.0 + (3.5 - sess_rank) * 0.04
                sess_adj = max(0.92, min(1.08, sess_adj))
                adjustments.append(sess_adj)
                reason = f"Session(avg={sess_rank:.1f},{data.get('session_trend','')})"

            if adjustments:
                combined = 1.0
                for a in adjustments:
                    combined *= a
                result[bn] = (combined, reason)

        return result


# ============================================================
# CLI
# ============================================================
if __name__ == "__main__":
    import sys
    import json

    if len(sys.argv) > 1 and sys.argv[1] == "racer":
        racer_no = sys.argv[2] if len(sys.argv) > 2 else "4444"
        rf = RacerRecentForm()
        result = rf.fetch_racer_results(racer_no)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print("Usage:")
        print("  python recent_form.py racer <登録番号>")
        print("  例: python recent_form.py racer 4444")
