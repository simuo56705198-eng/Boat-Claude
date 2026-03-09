"""
historical_scraper.py — Historical Race Data Collector for Backtesting
=======================================================================
boatrace.jp から過去のレースデータを一括収集し、
Walk-Forward バックテスト用のアーカイブを構築する。

収集するデータ（1レースあたり）:
  1. racelist: 選手情報（級別、体重、モーター、全国勝率、平均ST）
  2. beforeinfo: 展示データ（展示タイム、展示ST、チルト、環境情報）
  3. odds: 全オッズ（単勝/複勝/2連単/2連複/3連単/3連複/拡連複）
  4. result: 着順 + 決まり手 + 払戻金

URL構造:
  結果一覧: /race/resultlist?jcd={jcd}&hd={date}
  → 各レースへのリンクから個別ページを取得

サーバ負荷対策:
  - リクエスト間隔: 最低2秒（設定可能）
  - 1日あたりの最大リクエスト数: 制限あり
  - レジューム機能: 途中で止めても続きから再開
  - User-Agent: 一般的なブラウザを模倣
  - 時間帯: 深夜帯（1:00-6:00）に実行推奨

使い方:
  # 特定場・特定日
  python historical_scraper.py --venue 平和島 --date 20260305

  # 特定場・日付範囲
  python historical_scraper.py --venue 平和島 --from 20251205 --to 20260305

  # 全場・日付範囲（非常に時間がかかる）
  python historical_scraper.py --all --from 20260101 --to 20260305

  # レジューム（中断した場合の続行）
  python historical_scraper.py --resume
"""
import requests
import re
import os
import json
import csv
import time
import logging
import argparse
from datetime import datetime, timedelta, date
from bs4 import BeautifulSoup
from typing import Dict, List, Optional, Tuple
import concurrent.futures

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("rtpt.historical_scraper")

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
BASE_URL = "https://www.boatrace.jp/owpc/pc/race"

JCD_MAP = {
    "桐生":"01","戸田":"02","江戸川":"03","平和島":"04","多摩川":"05",
    "浜名湖":"06","蒲郡":"07","常滑":"08","津":"09","三国":"10",
    "びわこ":"11","住之江":"12","尼崎":"13","鳴門":"14","丸亀":"15",
    "児島":"16","宮島":"17","徳山":"18","下関":"19","若松":"20",
    "芦屋":"21","福岡":"22","唐津":"23","大村":"24"
}
JCD_REVERSE = {v: k for k, v in JCD_MAP.items()}

# === 設定 ===
DEFAULT_CONFIG = {
    "request_interval": 3.0,       # リクエスト間隔（秒）
    "page_group_interval": 5.0,    # 1レース(7ページ)取得後の追加待機（秒）
    "race_interval": 3.0,          # レース間の追加待機（秒）
    "venue_interval": 10.0,        # 場が変わる時の追加待機（秒）
    "max_retries": 3,              # リトライ回数
    "retry_delay": 10.0,           # リトライ待機（秒）
    "timeout": 15,                 # リクエストタイムアウト（秒）
    "archive_dir": "race_data_archive",
    "progress_file": "scrape_progress.json",
    "skip_existing": True,         # 既存データをスキップ
}


def extract_float(text):
    if not text: return 0.0
    m = re.search(r'-?[\d.]+', str(text))
    return float(m.group()) if m else 0.0


class PoliteSession:
    """サーバに優しいHTTPセッション"""

    def __init__(self, config=None):
        self.config = config or DEFAULT_CONFIG
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.last_request_time = 0
        self.request_count = 0

    def get(self, url: str) -> Optional[str]:
        """レート制限付きGET"""
        # 最低間隔を保証
        elapsed = time.time() - self.last_request_time
        wait = self.config["request_interval"] - elapsed
        if wait > 0:
            time.sleep(wait)

        for attempt in range(self.config["max_retries"]):
            try:
                res = self.session.get(url, timeout=self.config["timeout"])
                self.last_request_time = time.time()
                self.request_count += 1

                if res.status_code == 200:
                    res.encoding = 'utf-8'
                    return res.text
                elif res.status_code == 404:
                    return None  # ページが存在しない（開催なし）
                elif res.status_code == 503:
                    logger.warning(f"503 Service Unavailable. {self.config['retry_delay']}秒待機...")
                    time.sleep(self.config["retry_delay"] * (attempt + 1))
                else:
                    logger.warning(f"HTTP {res.status_code}: {url}")
                    time.sleep(self.config["retry_delay"])

            except requests.exceptions.Timeout:
                logger.warning(f"タイムアウト (attempt {attempt+1}): {url}")
                time.sleep(self.config["retry_delay"])
            except requests.exceptions.ConnectionError:
                logger.warning(f"接続エラー (attempt {attempt+1}): {url}")
                time.sleep(self.config["retry_delay"] * 2)
            except Exception as e:
                logger.error(f"予期せぬエラー: {e}")
                time.sleep(self.config["retry_delay"])

        logger.error(f"取得失敗（全リトライ消費）: {url}")
        return None


class HistoricalScraper:
    """過去データ一括収集"""

    def __init__(self, config=None):
        self.config = config or DEFAULT_CONFIG
        self.session = PoliteSession(self.config)
        self.archive_dir = self.config["archive_dir"]
        os.makedirs(self.archive_dir, exist_ok=True)
        self.progress = self._load_progress()

    # ==========================================================
    # 進捗管理（レジューム機能）
    # ==========================================================
    def _load_progress(self) -> dict:
        pf = self.config["progress_file"]
        if os.path.exists(pf):
            try:
                with open(pf, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError):
                pass
        return {"completed": [], "failed": [], "last_run": ""}

    def _save_progress(self):
        with open(self.config["progress_file"], 'w', encoding='utf-8') as f:
            json.dump(self.progress, f, ensure_ascii=False, indent=2)

    def _is_completed(self, date_str: str, venue: str) -> bool:
        key = f"{date_str}_{venue}"
        return key in self.progress["completed"]

    def _mark_completed(self, date_str: str, venue: str):
        key = f"{date_str}_{venue}"
        if key not in self.progress["completed"]:
            self.progress["completed"].append(key)
        self._save_progress()

    def _mark_failed(self, date_str: str, venue: str, reason: str):
        key = f"{date_str}_{venue}"
        self.progress["failed"].append({"key": key, "reason": reason, "time": datetime.now().isoformat()})
        self._save_progress()

    # ==========================================================
    # メイン収集ロジック
    # ==========================================================
    def scrape_venue_date(self, date_str: str, venue: str) -> int:
        """
        1場1日分の全レースデータを収集。
        Returns: 収集成功したレース数
        """
        jcd = JCD_MAP.get(venue)
        if not jcd:
            logger.error(f"不明な場: {venue}")
            return 0

        if self.config["skip_existing"] and self._is_completed(date_str, venue):
            logger.info(f"  スキップ（収集済み）: {venue} {date_str}")
            return 0

        # Step 1: resultlist から開催レース一覧を取得
        resultlist_url = f"{BASE_URL}/resultlist?jcd={jcd}&hd={date_str}"
        html = self.session.get(resultlist_url)
        if not html:
            logger.info(f"  開催なし or 取得失敗: {venue} {date_str}")
            return 0

        race_numbers = self._parse_resultlist(html)
        if not race_numbers:
            logger.info(f"  レースなし: {venue} {date_str}")
            return 0

        logger.info(f"  {venue} {date_str}: {len(race_numbers)}レース検出")
        collected = 0

        for rno in race_numbers:
            # 既存チェック（レース単位）
            fname = f"{date_str}_{venue}_{rno}R.json"
            fpath = os.path.join(self.archive_dir, fname)
            if self.config["skip_existing"] and os.path.exists(fpath):
                collected += 1
                continue

            race_data = self._scrape_single_race(date_str, venue, jcd, rno)
            if race_data:
                # 結果データも取得して付加
                result = self._scrape_result(date_str, jcd, rno)
                archive = {
                    "race_data": race_data,
                    "actual_result": result,
                    "scraped_at": datetime.now().isoformat(),
                }
                with open(fpath, 'w', encoding='utf-8') as f:
                    json.dump(archive, f, ensure_ascii=False, indent=2)
                collected += 1
                logger.info(f"    {rno}R: ✅ 保存完了")
            else:
                logger.warning(f"    {rno}R: ❌ 取得失敗")

            # レース間待機
            time.sleep(self.config["race_interval"])

        if collected == len(race_numbers):
            self._mark_completed(date_str, venue)
        elif collected == 0:
            self._mark_failed(date_str, venue, "全レース取得失敗")

        return collected

    def scrape_date_range(self, venue: str, from_date: str, to_date: str) -> dict:
        """日付範囲で1場を収集"""
        start = datetime.strptime(from_date, "%Y%m%d")
        end = datetime.strptime(to_date, "%Y%m%d")
        total_races = 0
        total_days = 0

        current = start
        while current <= end:
            ds = current.strftime("%Y%m%d")
            logger.info(f"=== {venue} {ds} ===")
            n = self.scrape_venue_date(ds, venue)
            total_races += n
            if n > 0:
                total_days += 1
            current += timedelta(days=1)
            time.sleep(self.config["venue_interval"])

        return {"venue": venue, "from": from_date, "to": to_date,
                "days_with_data": total_days, "total_races": total_races}

    def scrape_all_venues(self, from_date: str, to_date: str) -> dict:
        """全場・日付範囲で収集"""
        results = {}
        for venue in JCD_MAP.keys():
            logger.info(f"\n{'='*50}")
            logger.info(f"場: {venue}")
            logger.info(f"{'='*50}")
            r = self.scrape_date_range(venue, from_date, to_date)
            results[venue] = r
            time.sleep(self.config["venue_interval"])
        return results

    # ==========================================================
    # ページ解析
    # ==========================================================
    def _parse_resultlist(self, html: str) -> List[int]:
        """resultlist ページからレース番号一覧を取得"""
        soup = BeautifulSoup(html, 'html.parser')
        race_numbers = []

        # パターン1: テーブルの各行からレース番号を抽出
        for link in soup.select('a[href*="raceresult"]'):
            href = link.get('href', '')
            m = re.search(r'rno=(\d+)', href)
            if m:
                rno = int(m.group(1))
                if 1 <= rno <= 12 and rno not in race_numbers:
                    race_numbers.append(rno)

        # パターン2: テーブルのヘッダーからR番号
        if not race_numbers:
            for el in soup.select('.is-fs14, .is-fBold'):
                m = re.search(r'(\d{1,2})R', el.text)
                if m:
                    rno = int(m.group(1))
                    if 1 <= rno <= 12 and rno not in race_numbers:
                        race_numbers.append(rno)

        return sorted(race_numbers)

    def _scrape_single_race(self, date_str, venue, jcd, rno) -> Optional[dict]:
        """1レースの全データ（racelist + beforeinfo + odds）を取得"""
        race_data = {
            "metadata": {"date": date_str, "stadium": venue, "race_number": f"{rno}R"},
            "environment": {},
            "racelist": {str(i): {} for i in range(1, 7)},
            "odds": {"3連単": {}, "3連複": {}, "2連単": {}, "2連複": {},
                     "拡連複": {}, "単勝": {}, "複勝": {}}
        }

        urls = {
            "racelist": f"{BASE_URL}/racelist?rno={rno}&jcd={jcd}&hd={date_str}",
            "beforeinfo": f"{BASE_URL}/beforeinfo?rno={rno}&jcd={jcd}&hd={date_str}",
            "odds3t": f"{BASE_URL}/odds3t?rno={rno}&jcd={jcd}&hd={date_str}",
            "odds3f": f"{BASE_URL}/odds3f?rno={rno}&jcd={jcd}&hd={date_str}",
            "odds2tf": f"{BASE_URL}/odds2tf?rno={rno}&jcd={jcd}&hd={date_str}",
            "oddsk": f"{BASE_URL}/oddsk?rno={rno}&jcd={jcd}&hd={date_str}",
            "oddstf": f"{BASE_URL}/oddstf?rno={rno}&jcd={jcd}&hd={date_str}",
        }

        html_data = {}
        for key, url in urls.items():
            html = self.session.get(url)
            html_data[key] = html if html else ""
            # ページ間の短い待機（グループ内）
            time.sleep(0.5)

        # 追加待機（7ページ取得後）
        time.sleep(self.config["page_group_interval"])

        # パース（app.pyと同じロジックを再利用）
        try:
            self._parse_racelist(html_data.get("racelist", ""), race_data)
            self._parse_beforeinfo(html_data.get("beforeinfo", ""), race_data)
            self._parse_all_odds(html_data, race_data)
        except Exception as e:
            logger.error(f"    パースエラー {rno}R: {e}")
            return None

        # 最低限のデータがあるか確認
        has_racelist = any(race_data["racelist"][str(i)].get("name") for i in range(1, 7))
        has_odds = len(race_data["odds"].get("単勝", {})) > 0

        if not has_racelist:
            logger.warning(f"    {rno}R: 選手データなし")
            return None

        # [Bug#35修正] オッズがない場合もスキップ（バックテストに使えないため）
        if not has_odds:
            logger.warning(f"    {rno}R: オッズデータなし（保存スキップ）")
            return None

        return race_data

    def _scrape_result(self, date_str, jcd, rno) -> Optional[dict]:
        """レース結果を取得"""
        url = f"{BASE_URL}/raceresult?rno={rno}&jcd={jcd}&hd={date_str}"
        html = self.session.get(url)
        if not html:
            return None

        soup = BeautifulSoup(html, 'html.parser')
        result = {"1st": 0, "2nd": 0, "3rd": 0, "payouts": {}, "kimarite": ""}

        # 着順
        for table in soup.select('.table1'):
            rows = table.select('tbody tr')
            for row in rows:
                tds = row.find_all('td')
                if len(tds) < 2:
                    continue
                rank_text = tds[0].text.strip()
                # 艇番を探す
                boat_match = re.search(r'[1-6]', tds[1].text.strip())
                if not boat_match:
                    continue
                boat_no = int(boat_match.group())
                if rank_text == '1':
                    result["1st"] = boat_no
                elif rank_text == '2':
                    result["2nd"] = boat_no
                elif rank_text == '3':
                    result["3rd"] = boat_no

            if result["1st"] > 0:
                break

        # 決まり手
        # [Bug#34修正] 部分文字列の長い順にチェック（"まくり差し" → "まくり" → "差し"）
        for el in soup.select('.table1_boatImage1Time, .is-fs12'):
            text = el.text.strip()
            for km in ["まくり差し", "まくり", "逃げ", "差し", "抜き", "恵まれ"]:
                if km in text:
                    result["kimarite"] = km
                    break
            if result["kimarite"]:
                break

        # 払戻金
        # [Bug#21修正] 同一券種で複数行ある場合にリストで保存
        # [Bug#25修正] キー名を "payout" に統一（backtest_system.Reconciler と整合）
        payout_section = soup.select('.is-payout1, .table1')
        for table in payout_section:
            rows = table.select('tr')
            current_type = ""
            for row in rows:
                th = row.select_one('th')
                if th:
                    text = th.text.strip()
                    for bt in ["3連単", "3連複", "2連単", "2連複", "拡連複", "単勝", "複勝"]:
                        if bt in text:
                            current_type = bt
                            break

                tds = row.find_all('td')
                if current_type and len(tds) >= 2:
                    combo = tds[0].text.strip()
                    payout_text = tds[-1].text.strip().replace('¥', '').replace(',', '').replace('円', '')
                    payout_match = re.search(r'[\d]+', payout_text)
                    if payout_match and combo:
                        try:
                            entry = {
                                "combo": combo,
                                "payout": int(payout_match.group()),
                            }
                            # 単一結果の券種はそのまま、複数結果はリストで
                            if current_type in ("拡連複", "複勝"):
                                if current_type not in result["payouts"]:
                                    result["payouts"][current_type] = []
                                if isinstance(result["payouts"][current_type], list):
                                    result["payouts"][current_type].append(entry)
                                else:
                                    result["payouts"][current_type] = [result["payouts"][current_type], entry]
                            else:
                                result["payouts"][current_type] = entry
                        except ValueError:
                            pass

        if result["1st"] == 0:
            return None
        return result

    # ==========================================================
    # パーサー（app.pyから移植・簡略化）
    # ==========================================================
    def _parse_racelist(self, html_text, race_data):
        if not html_text: return
        soup = BeautifulSoup(html_text, 'html.parser')
        tbodies = soup.select('.table1.is-tableFixed__3rdadd tbody.is-fs12')
        for tbody in tbodies:
            trs = tbody.find_all('tr')
            if not trs: continue
            tds = trs[0].find_all('td')
            if len(tds) < 7: continue
            b_raw = tds[0].text.strip()
            bm = re.search(r'[1-6１-６]', b_raw)
            if not bm: continue
            b_no = str(int(bm.group().translate(str.maketrans('１２３４５６', '123456'))))

            cls_div = tbody.select_one('div.is-fs11')
            rank = ""
            if cls_div:
                rs = cls_div.select_one('span')
                if rs: rank = rs.text.strip()

            name_el = tbody.select_one('.is-fs18.is-fBold')
            name = name_el.text.strip().replace('\u3000', ' ') if name_el else ""

            # 登録番号を取得（直近走データ取得に必要）
            toban = ""
            toban_link = tbody.select_one('a[href*="toban"]')
            if toban_link:
                tm = re.search(r'toban=(\d+)', toban_link.get('href', ''))
                if tm: toban = tm.group(1)

            wm = re.search(r'([\d.]+)kg', tds[2].text)
            weight = float(wm.group(1)) if wm else 0.0

            st_txt = [x.strip() for x in tds[3].get_text(separator='\n').split('\n') if x.strip()]
            nat = [x.strip() for x in tds[4].get_text(separator='\n').split('\n') if x.strip()]
            loc = [x.strip() for x in tds[5].get_text(separator='\n').split('\n') if x.strip()]
            mot = [x.strip() for x in tds[6].get_text(separator='\n').split('\n') if x.strip()]

            race_data["racelist"][b_no].update({
                "name": name, "class": rank, "weight": weight,
                "racer_no": toban,
                "win_rate_national": extract_float(nat[0]) if nat else 0.0,
                "win_rate_local": extract_float(loc[0]) if loc else 0.0,
                "motor_no": mot[0] if mot else '-',
                "motor_2ren": extract_float(mot[1]) if len(mot) > 1 else 30.0,
                "avg_st": extract_float(st_txt[-1]) if st_txt else 0.15,
            })

    def _parse_beforeinfo(self, html_text, race_data):
        if not html_text: return
        soup = BeautifulSoup(html_text, 'html.parser')
        env = race_data["environment"]

        t_el = soup.select_one('.is-temperature .weather1_bodyUnitLabelData')
        if t_el: env['temperature'] = extract_float(t_el.text)
        w_el = soup.select_one('.is-weather .weather1_bodyUnitLabelTitle')
        if w_el: env['weather'] = w_el.text.strip()
        ws_el = soup.select_one('.is-wind .weather1_bodyUnitLabelData')
        if ws_el: env['wind_speed'] = extract_float(ws_el.text)
        wt_el = soup.select_one('.is-waterTemperature .weather1_bodyUnitLabelData')
        if wt_el: env['water_temp'] = extract_float(wt_el.text)
        wh_el = soup.select_one('.is-wave .weather1_bodyUnitLabelData')
        if wh_el: env['wave_height'] = extract_float(wh_el.text)

        # 風向き（16方位コードも保存）
        wd_img = soup.select_one('.is-windDirection .weather1_bodyUnitImage')
        if wd_img and wd_img.has_attr('class'):
            for cls in wd_img['class']:
                if cls.startswith('is-wind') and cls not in ['is-windDirection', 'is-wind']:
                    try:
                        num = int(cls.replace('is-wind', ''))
                        env['wind_direction_code'] = num  # 生コード保存
                        dm = {i: "追い風" if i in [1,2,3,4,14,15,16] else "横風" if i in [5,13] else "向かい風" for i in range(1,17)}
                        env['wind_direction'] = dm.get(num, "無風")
                    except ValueError: pass
        if env.get('wind_speed') == 0.0: env['wind_direction'] = "無風"

        # 展示データ
        for tbody in soup.select('.table1 tbody'):
            trs = tbody.find_all('tr')
            if not trs: continue
            tds = trs[0].find_all('td')
            b_no = None; bi = -1
            for i, td in enumerate(tds):
                if td.get('class') and any(c.startswith('is-boatColor') for c in td.get('class')):
                    m = re.search(r'\d+', td.text)
                    if m: b_no = m.group(); bi = i
                    break
            if b_no and bi != -1 and b_no in race_data["racelist"]:
                if len(tds) > bi + 4:
                    race_data["racelist"][b_no].update({
                        "tilt": extract_float(tds[bi + 3].text),
                        "exhibition_time": extract_float(tds[bi + 4].text)
                    })

        for ci, div in enumerate(soup.select('.table1_boatImage1'), 1):
            bn_el = div.select_one('.table1_boatImage1Number')
            st_el = div.select_one('.table1_boatImage1Time')
            if bn_el and st_el:
                m = re.search(r'\d+', bn_el.text)
                if m:
                    b = m.group()
                    if b in race_data["racelist"]:
                        race_data["racelist"][b].update({
                            "start_course": ci,
                            "start_exhibition_st": st_el.text.strip()
                        })

    def _parse_all_odds(self, html_dict, race_data):
        """オッズパーサー（app.pyから移植。変更なし。）"""
        for otype in ['odds3t', 'odds3f', 'odds2tf']:
            html = html_dict.get(otype)
            if not html: continue
            soup = BeautifulSoup(html, 'html.parser')
            tbs = soup.select('tbody.is-p3-0')
            if otype == 'odds3t': key, sep = '3連単', '-'
            elif otype == 'odds3f': key, sep = '3連複', '='
            if 'odds3' in otype:
                tb = tbs[0] if tbs else None
                if not tb: continue
                cur_snd, rem_row = [None]*6, [0]*6
                for row in tb.select('tr'):
                    tds = row.find_all('td'); idx = 0
                    for c in range(6):
                        if rem_row[c] == 0:
                            if idx + 2 >= len(tds): break
                            snd_td, trd_td, o_td = tds[idx], tds[idx+1], tds[idx+2]; idx += 3
                            cur_snd[c], rem_row[c] = snd_td, int(snd_td.get('rowspan', 1))
                        else:
                            if idx + 1 >= len(tds): break
                            trd_td, o_td = tds[idx], tds[idx+1]; idx += 2; snd_td = cur_snd[c]
                        rem_row[c] -= 1
                        if "is-disabled" not in o_td.get('class', []):
                            race_data["odds"][key][f"{c+1}{sep}{snd_td.text.strip()}{sep}{trd_td.text.strip()}"] = extract_float(o_td.text)
            else:
                for i, k in enumerate(["2連単", "2連複"]):
                    if len(tbs) > i:
                        s = '-' if i == 0 else '='
                        for row in tbs[i].select('tr'):
                            tds = row.find_all('td')
                            for c in range(6):
                                if c*2+1 < len(tds) and "is-disabled" not in tds[c*2].get('class', []):
                                    race_data["odds"][k][f"{c+1}{s}{tds[c*2].text.strip()}"] = extract_float(tds[c*2+1].text)

        html_k = html_dict.get('oddsk')
        if html_k:
            tbk = BeautifulSoup(html_k, 'html.parser').select_one('tbody.is-p3-0')
            if tbk:
                for row in tbk.select('tr'):
                    tds = row.find_all('td')
                    for c in range(6):
                        if c*2+1 < len(tds) and "is-disabled" not in tds[c*2].get('class', []):
                            race_data["odds"]["拡連複"][f"{c+1}={tds[c*2].text.strip()}"] = tds[c*2+1].text.strip()

        html_tf = html_dict.get('oddstf')
        if html_tf:
            soup_tf = BeautifulSoup(html_tf, 'html.parser')
            for unit in soup_tf.select('.grid_unit'):
                label_el = unit.select_one('.title7_mainLabel')
                if not label_el: continue
                lt = label_el.text
                mode = "単勝" if "単勝" in lt else "複勝" if "複勝" in lt else None
                if not mode: continue
                for tr in unit.select('table tbody tr'):
                    tds = tr.select('td')
                    if len(tds) < 3: continue
                    bn = tds[0].text.strip(); val = tds[2].text.strip()
                    if "is-disabled" not in tds[2].get('class', []):
                        if mode == "単勝": race_data["odds"]["単勝"][bn] = extract_float(val)
                        else: race_data["odds"]["複勝"][bn] = val


# ==========================================================
# 収集状況レポート
# ==========================================================
class ArchiveReporter:
    """収集済みデータの統計を表示"""

    def __init__(self, archive_dir="race_data_archive"):
        self.archive_dir = archive_dir

    def report(self) -> dict:
        if not os.path.isdir(self.archive_dir):
            return {"error": "アーカイブなし"}

        files = [f for f in os.listdir(self.archive_dir) if f.endswith('.json')]
        if not files:
            return {"total_files": 0}

        dates = set()
        venues = set()
        with_result = 0
        with_odds = 0
        with_exhibition = 0

        for fname in files:
            parts = fname.replace('.json', '').split('_')
            if len(parts) >= 3:
                dates.add(parts[0])
                venues.add(parts[1])

            fpath = os.path.join(self.archive_dir, fname)
            try:
                with open(fpath, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if data.get("actual_result") and data["actual_result"].get("1st", 0) > 0:
                    with_result += 1
                rd = data.get("race_data", {})
                if rd.get("odds", {}).get("単勝"):
                    with_odds += 1
                rl = rd.get("racelist", {})
                if any(rl.get(str(i), {}).get("exhibition_time", 0) > 0 for i in range(1, 7)):
                    with_exhibition += 1
            except (json.JSONDecodeError, IOError):
                pass

        sorted_dates = sorted(dates)
        return {
            "total_files": len(files),
            "date_range": f"{sorted_dates[0]} ~ {sorted_dates[-1]}" if sorted_dates else "N/A",
            "unique_dates": len(dates),
            "unique_venues": len(venues),
            "with_result": with_result,
            "with_odds": with_odds,
            "with_exhibition": with_exhibition,
            "completeness": f"{with_result}/{len(files)} ({with_result/max(len(files),1)*100:.1f}%)",
            "backtest_ready": with_result >= 100,
        }


# ==========================================================
# CLI
# ==========================================================
def main():
    parser = argparse.ArgumentParser(description="RTPT 過去データ収集")
    parser.add_argument("--venue", type=str, help="場名（例: 平和島）")
    parser.add_argument("--date", type=str, help="単一日付 YYYYMMDD")
    parser.add_argument("--from", dest="from_date", type=str, help="開始日 YYYYMMDD")
    parser.add_argument("--to", dest="to_date", type=str, help="終了日 YYYYMMDD")
    parser.add_argument("--all", action="store_true", help="全場を収集")
    parser.add_argument("--report", action="store_true", help="収集状況レポート")
    parser.add_argument("--interval", type=float, default=3.0, help="リクエスト間隔（秒）デフォルト3.0")
    parser.add_argument("--resume", action="store_true", help="中断からレジューム")
    args = parser.parse_args()

    if args.report:
        reporter = ArchiveReporter()
        r = reporter.report()
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return

    config = dict(DEFAULT_CONFIG)
    config["request_interval"] = args.interval

    scraper = HistoricalScraper(config)

    if args.venue and args.date:
        # 単一場・単一日
        n = scraper.scrape_venue_date(args.date, args.venue)
        print(f"\n完了: {n}レース収集")

    elif args.venue and args.from_date and args.to_date:
        # 単一場・日付範囲
        r = scraper.scrape_date_range(args.venue, args.from_date, args.to_date)
        print(f"\n完了: {json.dumps(r, ensure_ascii=False, indent=2)}")

    elif args.all and args.from_date and args.to_date:
        # 全場・日付範囲
        print("⚠️  全場収集は非常に時間がかかります（1場1日≈2分 × 24場 × 日数）")
        print(f"推定時間: {24 * ((datetime.strptime(args.to_date, '%Y%m%d') - datetime.strptime(args.from_date, '%Y%m%d')).days + 1) * 2 / 60:.0f}時間")
        confirm = input("続行しますか？ [y/N]: ")
        if confirm.lower() == 'y':
            r = scraper.scrape_all_venues(args.from_date, args.to_date)
            print(f"\n完了")
        else:
            print("キャンセル")

    else:
        parser.print_help()
        print("\n例:")
        print("  python historical_scraper.py --venue 平和島 --date 20260305")
        print("  python historical_scraper.py --venue 住之江 --from 20251205 --to 20260305")
        print("  python historical_scraper.py --all --from 20260101 --to 20260305")
        print("  python historical_scraper.py --report")

    # 最終レポート
    reporter = ArchiveReporter()
    print(f"\n=== 収集状況 ===")
    print(json.dumps(reporter.report(), ensure_ascii=False, indent=2))
    print(f"総リクエスト数: {scraper.session.request_count}")


if __name__ == "__main__":
    main()
