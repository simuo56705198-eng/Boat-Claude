"""
kimarite_scraper.py — 決まり手（展開パターン）データの動的取得
================================================================
scenario_model.py のハードコード定数を、boatrace.jpの実データで置換する。

データソース:
  boatrace.jp/owpc/pc/data/stadiumdata/courseXX (場別コース別成績)
  → コースごとの1着率・2連対率・3連対率・決まり手(逃げ/差し/まくり/まくり差し)の割合

キャッシュ:
  場データは月単位で変化するため、1日1回の取得で十分。
  kimarite_cache/ に JSON でキャッシュ。
"""
import requests
import re
import os
import json
import time
import logging
from datetime import datetime, date
from bs4 import BeautifulSoup
from typing import Dict, Optional

logger = logging.getLogger("rtpt.kimarite")

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
CACHE_DIR = "kimarite_cache"

JCD_MAP = {
    "桐生": "01", "戸田": "02", "江戸川": "03", "平和島": "04", "多摩川": "05",
    "浜名湖": "06", "蒲郡": "07", "常滑": "08", "津": "09", "三国": "10",
    "びわこ": "11", "住之江": "12", "尼崎": "13", "鳴門": "14", "丸亀": "15",
    "児島": "16", "宮島": "17", "徳山": "18", "下関": "19", "若松": "20",
    "芦屋": "21", "福岡": "22", "唐津": "23", "大村": "24"
}


class KimariteScraper:
    """場別コース別の決まり手データを取得・キャッシュ"""

    def __init__(self, cache_dir: str = CACHE_DIR):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)

    def get_venue_kimarite(self, venue: str, force_refresh: bool = False) -> dict:
        """
        場の決まり手データを取得。キャッシュがあればそれを使う。

        Returns: {
            course(1-6): {
                "win_rate": float,        # 1着率
                "top2_rate": float,        # 2連対率
                "top3_rate": float,        # 3連対率
                "nigeshi": float,          # 逃げ率
                "sashi": float,            # 差し率
                "makuri": float,           # まくり率
                "makurizashi": float,      # まくり差し率
                "nuki": float,             # 抜き率
                "megumare": float,         # 恵まれ率
            }
        }
        """
        # キャッシュチェック
        cache_file = os.path.join(self.cache_dir, f"{venue}.json")
        if not force_refresh and os.path.exists(cache_file):
            try:
                with open(cache_file, 'r', encoding='utf-8') as f:
                    cached = json.load(f)
                # キャッシュが今日のものなら使用
                if cached.get("date") == date.today().isoformat():
                    return cached.get("data", {})
            except (json.JSONDecodeError, IOError):
                pass

        # スクレイピング
        data = self._scrape(venue)
        if data:
            # キャッシュ保存
            with open(cache_file, 'w', encoding='utf-8') as f:
                json.dump({
                    "venue": venue,
                    "date": date.today().isoformat(),
                    "data": data,
                }, f, ensure_ascii=False, indent=2)

        return data

    def _scrape(self, venue: str) -> dict:
        """boatrace.jpから場のコース別成績を取得"""
        jcd = JCD_MAP.get(venue)
        if not jcd:
            logger.warning(f"不明な場: {venue}")
            return {}

        # 場データページ
        # URLパターン: boatrace.jp/owpc/pc/data/stadium?jcd=XX
        url = f"https://www.boatrace.jp/owpc/pc/data/stadium?jcd={jcd}"
        try:
            res = requests.get(url, headers=HEADERS, timeout=10)
            res.raise_for_status()
            res.encoding = 'utf-8'
        except Exception as e:
            logger.warning(f"{venue}の場データ取得失敗: {e}")
            return {}

        soup = BeautifulSoup(res.text, 'html.parser')
        result = {}

        # コース別成績テーブルを探す
        tables = soup.select('.table1')
        course_table = None
        for table in tables:
            # テーブルヘッダーに「コース」や「1着率」があるものを特定
            headers = table.get_text()
            if "1着率" in headers and ("コース" in headers or "1コース" in headers):
                course_table = table
                break

        if not course_table:
            # 別のパターンを試す
            course_table = self._find_course_table(soup)

        if not course_table:
            logger.warning(f"{venue}のコース別成績テーブルが見つからない")
            return self._default_kimarite()

        rows = course_table.select('tbody tr')
        for i, row in enumerate(rows):
            tds = row.find_all('td')
            if len(tds) < 5:
                continue

            course = i + 1
            if course > 6:
                break

            # 各セルの数値を抽出
            values = []
            for td in tds:
                text = td.text.strip().replace('%', '').replace('％', '')
                m = re.search(r'[\d.]+', text)
                values.append(float(m.group()) / 100 if m else 0.0)

            # テーブル構造によって列の意味が異なる
            # 一般的: コース | 1着率 | 2連対率 | 3連対率 | 逃げ | 差し | まくり | まくり差し | 抜き | 恵まれ
            course_data = {
                "win_rate": values[0] if len(values) > 0 else 0.0,
                "top2_rate": values[1] if len(values) > 1 else 0.0,
                "top3_rate": values[2] if len(values) > 2 else 0.0,
            }

            # 決まり手の列を特定
            # 列数が9以上あれば決まり手あり
            if len(values) >= 9:
                course_data.update({
                    "nigeshi": values[3],
                    "sashi": values[4],
                    "makuri": values[5],
                    "makurizashi": values[6],
                    "nuki": values[7],
                    "megumare": values[8],
                })
            elif len(values) >= 6:
                # 決まり手が4種類の場合
                km_total = sum(values[3:])
                if km_total > 0:
                    course_data.update({
                        "nigeshi": values[3] if course == 1 else 0.0,
                        "sashi": values[3] if course >= 2 else 0.0,
                        "makuri": values[4] if len(values) > 4 else 0.0,
                        "makurizashi": values[5] if len(values) > 5 else 0.0,
                        "nuki": 0.03,
                        "megumare": 0.02,
                    })
            else:
                course_data.update(self._default_kimarite_for_course(course))

            # 正規化（合計が1.0になるように）
            km_keys = ["nigeshi", "sashi", "makuri", "makurizashi", "nuki", "megumare"]
            km_total = sum(course_data.get(k, 0) for k in km_keys)
            if km_total > 0:
                for k in km_keys:
                    course_data[k] = course_data.get(k, 0) / km_total

            result[course] = course_data

        # 6コース分揃っているか確認
        for c in range(1, 7):
            if c not in result:
                result[c] = self._default_kimarite_for_course(c)

        return result

    def _find_course_table(self, soup):
        """別パターンでコース別成績テーブルを探す"""
        for table in soup.select('table'):
            text = table.get_text()
            if "逃げ" in text and "差し" in text and "まくり" in text:
                return table
        return None

    def _default_kimarite(self) -> dict:
        """スクレイピング失敗時のデフォルト値"""
        return {c: self._default_kimarite_for_course(c) for c in range(1, 7)}

    def _default_kimarite_for_course(self, course: int) -> dict:
        """コースごとのデフォルト決まり手"""
        defaults = {
            1: {"win_rate": 0.55, "top2_rate": 0.72, "top3_rate": 0.82,
                "nigeshi": 0.92, "sashi": 0.0, "makuri": 0.0, "makurizashi": 0.0, "nuki": 0.05, "megumare": 0.03},
            2: {"win_rate": 0.15, "top2_rate": 0.40, "top3_rate": 0.58,
                "nigeshi": 0.0, "sashi": 0.62, "makuri": 0.22, "makurizashi": 0.0, "nuki": 0.10, "megumare": 0.06},
            3: {"win_rate": 0.13, "top2_rate": 0.33, "top3_rate": 0.50,
                "nigeshi": 0.0, "sashi": 0.12, "makuri": 0.38, "makurizashi": 0.35, "nuki": 0.10, "megumare": 0.05},
            4: {"win_rate": 0.11, "top2_rate": 0.28, "top3_rate": 0.45,
                "nigeshi": 0.0, "sashi": 0.20, "makuri": 0.30, "makurizashi": 0.38, "nuki": 0.08, "megumare": 0.04},
            5: {"win_rate": 0.06, "top2_rate": 0.17, "top3_rate": 0.32,
                "nigeshi": 0.0, "sashi": 0.08, "makuri": 0.25, "makurizashi": 0.45, "nuki": 0.15, "megumare": 0.07},
            6: {"win_rate": 0.03, "top2_rate": 0.12, "top3_rate": 0.25,
                "nigeshi": 0.0, "sashi": 0.10, "makuri": 0.22, "makurizashi": 0.40, "nuki": 0.18, "megumare": 0.10},
        }
        return defaults.get(course, defaults[6])


# ============================================================
# scenario_model.py との連携
# ============================================================
class DynamicScenarioModelFactory:
    """
    スクレイピングした実データでscenario_modelを生成。
    scenario_model.pyのハードコード定数を実データで上書きする。
    """

    def __init__(self):
        self.scraper = KimariteScraper()

    def create_model(self, venue: str):
        """
        実データベースのScenarioModelを生成。

        Returns: 更新済みのkimariteデータ（scenario_model.pyに渡す形式）
        """
        from scenario_model import ScenarioModel

        live_data = self.scraper.get_venue_kimarite(venue)
        if not live_data:
            return ScenarioModel(venue)  # フォールバック

        model = ScenarioModel(venue)

        # ライブデータでkimariteを上書き
        for course, data in live_data.items():
            if isinstance(course, int) and 1 <= course <= 6:
                model.kimarite[course] = {
                    "nigeshi": data.get("nigeshi", 0),
                    "sashi": data.get("sashi", 0),
                    "makuri": data.get("makuri", 0),
                    "makurizashi": data.get("makurizashi", 0),
                    "nuki": data.get("nuki", 0),
                    "megumare": data.get("megumare", 0),
                }

        return model

    def get_venue_summary(self, venue: str) -> dict:
        """場のコース別成績サマリー（UI表示用）"""
        data = self.scraper.get_venue_kimarite(venue)
        if not data:
            return {}

        summary = {}
        for course, d in data.items():
            top_km = max(
                ["nigeshi", "sashi", "makuri", "makurizashi"],
                key=lambda k: d.get(k, 0)
            )
            summary[course] = {
                "win_rate": f"{d.get('win_rate', 0)*100:.1f}%",
                "dominant_pattern": top_km,
                "dominant_pct": f"{d.get(top_km, 0)*100:.1f}%",
            }
        return summary


# ============================================================
# CLI
# ============================================================
if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        venue = sys.argv[1]
        scraper = KimariteScraper()
        data = scraper.get_venue_kimarite(venue, force_refresh=True)
        if data:
            print(f"=== {venue} コース別決まり手 ===")
            for course in range(1, 7):
                d = data.get(course, {})
                print(f"\n  {course}コース: 1着率{d.get('win_rate',0)*100:.1f}%")
                for km in ["nigeshi", "sashi", "makuri", "makurizashi", "nuki", "megumare"]:
                    val = d.get(km, 0) * 100
                    if val > 0:
                        bar = "█" * int(val / 2)
                        print(f"    {km:15s}: {val:5.1f}% {bar}")
        else:
            print(f"{venue}のデータ取得失敗")
    else:
        print("Usage: python kimarite_scraper.py <場名>")
        print("例: python kimarite_scraper.py 住之江")
