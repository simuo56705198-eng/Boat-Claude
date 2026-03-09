"""
dashboard.py — Streamlit Performance Dashboard (Standalone or Embedded)
========================================================================
app.pyのタブとして組み込むか、単独で起動可能。

表示内容:
  1. 累積P&L推移グラフ
  2. Calibration推移（推定確率 vs 実的中率のGapの時系列変化）
  3. α信頼度の変遷グラフ
  4. 券種別ROI推移
  5. 場別パフォーマンスヒートマップ
  6. ドローダウン可視化

起動:
  streamlit run dashboard.py
  または app.py のタブとして render_dashboard() を呼ぶ
"""
import streamlit as st
import json
import csv
import os
import math
from datetime import datetime, timedelta, date
from collections import defaultdict
from typing import Dict, List, Optional

LOG_FILE = "predictions_log.csv"
ALPHA_STATE_FILE = "alpha_reliability.json"


# ============================================================
# データローダー
# ============================================================
def load_log(log_path: str = LOG_FILE) -> List[dict]:
    """照合済みログを読み込み"""
    if not os.path.exists(log_path):
        return []
    with open(log_path, 'r', encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def load_alpha_state(path: str = ALPHA_STATE_FILE) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


# ============================================================
# 1. 累積P&L推移
# ============================================================
def render_cumulative_pnl(rows: List[dict]):
    """累積損益の時系列グラフ"""
    st.subheader("📈 累積P&L推移")

    reconciled = [r for r in rows if r.get("hit") in ("0", "1")]
    if not reconciled:
        st.info("照合済みデータがありません")
        return

    daily_pnl = defaultdict(float)
    for r in reconciled:
        d = r["date"]
        invested = int(r.get("recommended_yen", 100))
        payout = int(r.get("payout", 0)) if r["hit"] == "1" else 0
        daily_pnl[d] += (payout - invested)

    dates = sorted(daily_pnl.keys())
    cumulative = []
    running = 0
    for d in dates:
        running += daily_pnl[d]
        cumulative.append({"日付": d, "累積P&L": running, "日次P&L": daily_pnl[d]})

    if cumulative:
        # [Bug#30修正] Streamlitのline_chartにはリスト/DataFrameを渡す
        # dictのキーが日付文字列だとカテゴリ扱いで順序が崩れる
        chart_dates = [item["日付"] for item in cumulative]
        chart_values = [item["累積P&L"] for item in cumulative]

        import pandas as pd
        df = pd.DataFrame({"累積P&L": chart_values}, index=pd.to_datetime(chart_dates))
        st.line_chart(df, use_container_width=True)

        # ドローダウン計算
        peak = 0
        max_dd = 0
        dd_series = []
        for item in cumulative:
            val = item["累積P&L"]
            if val > peak:
                peak = val
            dd = peak - val
            if dd > max_dd:
                max_dd = dd
            dd_series.append({"日付": item["日付"], "ドローダウン": -dd})

        col1, col2, col3 = st.columns(3)
        col1.metric("最終P&L", f"¥{cumulative[-1]['累積P&L']:+,.0f}")
        col2.metric("最大ドローダウン", f"¥{max_dd:,.0f}")
        col3.metric("日数", f"{len(dates)}日")


# ============================================================
# 2. Calibration推移
# ============================================================
def render_calibration_trend(rows: List[dict]):
    """Calibration（推定確率 vs 実的中率）の推移"""
    st.subheader("🔬 Calibration推移")

    reconciled = [r for r in rows if r.get("hit") in ("0", "1")]
    if len(reconciled) < 20:
        st.info("Calibration分析には照合済み20件以上が必要です")
        return

    # 20件ごとのローリングCalibration
    window = 20
    cal_points = []
    for i in range(window, len(reconciled) + 1, max(1, window // 4)):
        batch = reconciled[max(0, i - window):i]
        if not batch:
            continue

        # 推定確率の平均
        avg_prob = sum(float(r.get("prob_pct", 0)) for r in batch) / len(batch)
        # 実的中率
        actual_rate = sum(1 for r in batch if r["hit"] == "1") / len(batch) * 100
        # Gap
        gap = actual_rate - avg_prob
        # Brier Score
        brier = sum(
            (float(r.get("prob_pct", 0)) / 100 - (1.0 if r["hit"] == "1" else 0.0)) ** 2
            for r in batch
        ) / len(batch)

        cal_points.append({
            "サンプル": i,
            "推定確率(平均)": round(avg_prob, 1),
            "実的中率": round(actual_rate, 1),
            "Gap": round(gap, 1),
            "Brier Score": round(brier, 4),
        })

    if cal_points:
        # Gap推移のグラフ
        import pandas as pd
        df_gap = pd.DataFrame(cal_points).set_index("サンプル")
        st.line_chart(df_gap[["Gap"]], use_container_width=True)
        st.caption("Gap > 0: 過小評価（もっと賭けてよい）/ Gap < 0: 過大評価（賭けすぎ）")

        # Brier Score推移
        st.line_chart(df_gap[["Brier Score"]], use_container_width=True)
        st.caption("Brier Score: 低いほど確率推定が正確（0.15以下が目標）")

        # 最新のCalibration状態
        latest = cal_points[-1]
        col1, col2, col3 = st.columns(3)
        col1.metric("最新Gap", f"{latest['Gap']:+.1f}%")
        col2.metric("最新Brier", f"{latest['Brier Score']:.4f}")
        col3.metric(
            "状態",
            "🟢 良好" if abs(latest['Gap']) < 5 and latest['Brier Score'] < 0.20
            else "🟡 要注意" if abs(latest['Gap']) < 10
            else "🔴 要改善"
        )


# ============================================================
# 3. α信頼度推移
# ============================================================
def render_alpha_reliability(alpha_state: dict):
    """各αソースの信頼度表示"""
    st.subheader("🧪 α信頼度レポート")

    if not alpha_state:
        st.info("αの学習データがまだありません。レースを蓄積してください。")
        return

    table_data = []
    for src, data in alpha_state.items():
        total = data.get("total_fires", 0)
        hits = data.get("hits", 0)
        hit_rate = hits / max(total, 1) * 100
        rel = data.get("reliability", 1.0)

        status = (
            "⏳ 学習中" if total < 10 else
            "🟢 効果あり" if rel >= 1.1 else
            "🟡 中立" if rel >= 0.9 else
            "🔴 要見直し"
        )

        table_data.append({
            "αソース": src,
            "発火回数": total,
            "的中": hits,
            "的中率": f"{hit_rate:.1f}%",
            "EWMA": f"{data.get('ewma_hit_rate', 0.5) * 100:.1f}%",
            "信頼度": f"{rel:.3f}",
            "ステータス": status,
        })

    st.dataframe(table_data, use_container_width=True, hide_index=True)

    # 信頼度バーチャート
    if table_data:
        chart_data = {
            d["αソース"]: d.get("reliability", "1.000")
            for d in table_data
        }
        # 数値に変換
        chart_numeric = {}
        for k, v in chart_data.items():
            try:
                chart_numeric[k] = float(v)
            except (ValueError, TypeError):
                chart_numeric[k] = 1.0

        st.bar_chart(chart_numeric, use_container_width=True)
        st.caption("信頼度 1.0 = 中立 / >1.0 = 効果あり / <1.0 = 要見直し")


# ============================================================
# 4. 券種別ROI
# ============================================================
def render_type_performance(rows: List[dict]):
    """券種別のROI推移"""
    st.subheader("📊 券種別パフォーマンス")

    reconciled = [r for r in rows if r.get("hit") in ("0", "1")]
    if not reconciled:
        st.info("照合済みデータがありません")
        return

    by_type = defaultdict(lambda: {"bets": 0, "hits": 0, "invested": 0, "payout": 0})
    for r in reconciled:
        bt = r["type"]
        by_type[bt]["bets"] += 1
        by_type[bt]["invested"] += int(r.get("recommended_yen", 100))
        if r["hit"] == "1":
            by_type[bt]["hits"] += 1
            by_type[bt]["payout"] += int(r.get("payout", 0))

    table = []
    for bt, d in by_type.items():
        roi = (d["payout"] - d["invested"]) / max(d["invested"], 1) * 100
        table.append({
            "券種": bt,
            "ベット数": d["bets"],
            "的中数": d["hits"],
            "的中率": f"{d['hits'] / max(d['bets'], 1) * 100:.1f}%",
            "投資額": f"¥{d['invested']:,}",
            "回収額": f"¥{d['payout']:,}",
            "ROI": f"{roi:+.1f}%",
        })

    st.dataframe(table, use_container_width=True, hide_index=True)


# ============================================================
# 5. 場別パフォーマンス
# ============================================================
def render_venue_performance(rows: List[dict]):
    """場別のパフォーマンスヒートマップ（テーブル）"""
    st.subheader("🏟️ 場別パフォーマンス")

    reconciled = [r for r in rows if r.get("hit") in ("0", "1")]
    if not reconciled:
        st.info("照合済みデータがありません")
        return

    by_venue = defaultdict(lambda: {"bets": 0, "hits": 0, "invested": 0, "payout": 0})
    for r in reconciled:
        v = r.get("stadium", "不明")
        by_venue[v]["bets"] += 1
        by_venue[v]["invested"] += int(r.get("recommended_yen", 100))
        if r["hit"] == "1":
            by_venue[v]["hits"] += 1
            by_venue[v]["payout"] += int(r.get("payout", 0))

    table = []
    for v, d in sorted(by_venue.items(), key=lambda x: x[1]["payout"] - x[1]["invested"], reverse=True):
        roi = (d["payout"] - d["invested"]) / max(d["invested"], 1) * 100
        pnl = d["payout"] - d["invested"]
        table.append({
            "場": v,
            "ベット数": d["bets"],
            "的中率": f"{d['hits'] / max(d['bets'], 1) * 100:.1f}%",
            "P&L": f"¥{pnl:+,}",
            "ROI": f"{roi:+.1f}%",
            "評価": "🟢" if roi > 0 else "🔴",
        })

    st.dataframe(table, use_container_width=True, hide_index=True)
    st.caption("ROIがプラスの場に注力し、マイナスの場は要因分析・改善 or 見送り")


# ============================================================
# 6. 統計サマリー
# ============================================================
def render_summary_stats(rows: List[dict]):
    """全体の統計サマリー"""
    reconciled = [r for r in rows if r.get("hit") in ("0", "1")]
    if not reconciled:
        return

    total_bets = len(reconciled)
    total_invested = sum(int(r.get("recommended_yen", 100)) for r in reconciled)
    total_payout = sum(int(r.get("payout", 0)) for r in reconciled if r["hit"] == "1")
    hits = sum(1 for r in reconciled if r["hit"] == "1")
    roi = (total_payout - total_invested) / max(total_invested, 1) * 100

    # 日数
    dates = set(r["date"] for r in reconciled)
    n_days = len(dates)

    # 日次P&L
    daily_pnl = defaultdict(float)
    daily_inv = defaultdict(float)
    for r in reconciled:
        d = r["date"]
        inv = int(r.get("recommended_yen", 100))
        pay = int(r.get("payout", 0)) if r["hit"] == "1" else 0
        daily_pnl[d] += (pay - inv)
        daily_inv[d] += inv

    daily_returns = [daily_pnl[d] / max(daily_inv[d], 1) for d in sorted(daily_pnl.keys())]
    if len(daily_returns) > 1:
        mean_r = sum(daily_returns) / len(daily_returns)
        std_r = max(0.001, (sum((r - mean_r) ** 2 for r in daily_returns) / len(daily_returns)) ** 0.5)
        sharpe = mean_r / std_r * (252 ** 0.5)
    else:
        sharpe = 0

    # 連敗記録
    max_losing = 0
    current_losing = 0
    for r in reconciled:
        if r["hit"] == "0":
            current_losing += 1
            max_losing = max(max_losing, current_losing)
        else:
            current_losing = 0

    st.subheader("📋 全体統計")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("総ベット数", f"{total_bets}回")
    c2.metric("ROI", f"{roi:+.1f}%")
    c3.metric("Sharpe (年率)", f"{sharpe:.2f}")
    c4.metric("運用日数", f"{n_days}日")

    c5, c6, c7, c8 = st.columns(4)
    c5.metric("的中率", f"{hits / max(total_bets, 1) * 100:.1f}%")
    c6.metric("最大連敗", f"{max_losing}連敗")
    c7.metric("投資総額", f"¥{total_invested:,}")
    c8.metric("回収総額", f"¥{total_payout:,}")


# ============================================================
# メインレンダー（app.pyから呼ぶ or 単独起動）
# ============================================================
def render_dashboard():
    """ダッシュボード全体を描画"""
    rows = load_log()
    alpha_state = load_alpha_state()

    if not rows:
        st.info("まだデータがありません。解析を実行して予想ログを蓄積してください。")
        st.markdown("""
        ### 始め方
        1. **app.py** で解析を実行（予想ログが自動保存されます）
        2. **結果照合** ボタンでレース結果を自動取得
        3. 20件以上溜まったらこのダッシュボードが機能し始めます
        """)
        return

    render_summary_stats(rows)
    st.divider()
    render_cumulative_pnl(rows)
    st.divider()
    render_calibration_trend(rows)
    st.divider()
    render_alpha_reliability(alpha_state)
    st.divider()
    render_type_performance(rows)
    st.divider()
    render_venue_performance(rows)


# ============================================================
# 単独起動時
# ============================================================
if __name__ == "__main__":
    st.set_page_config(page_title="RTPT Dashboard", layout="wide")
    st.title("📊 RTPT v7.3 — パフォーマンスダッシュボード")
    render_dashboard()
