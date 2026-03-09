"""
config.py — Centralized Configuration + Logging Setup
=======================================================
全設定を1箇所で管理。環境変数 → config.json → デフォルト の優先順で読む。
"""
import os
import json
import logging
import logging.handlers
from datetime import datetime

# ============================================================
# デフォルト設定
# ============================================================
DEFAULTS = {
    # === バンクロール ===
    "initial_bankroll": 10000,
    "daily_dd_limit": 0.20,
    "total_dd_limit": 0.30,
    "max_daily_races": 12,
    "losing_streak_threshold": 5,

    # === エンジン ===
    "kelly_fraction": 0.25,
    "max_bet_ratio": 0.20,
    "max_targets": 6,
    "ev_threshold_2ren": 1.30,
    "ev_threshold_3ren": 1.60,
    "ev_threshold_wide": 1.20,
    "henery_gamma": 0.87,
    "shrinkage_factor": 0.15,
    "alpha_soft_cap": 0.40,
    "selection_bias_base": 50,
    "selection_bias_mult": 0.05,
    "correlation_penalty": 0.70,

    # === レース適性 ===
    "min_suitability_score": 40,
    "min_data_quality_score": 0.6,

    # === パス ===
    "log_file": "predictions_log.csv",
    "archive_dir": "race_data_archive",
    "snapshot_dir": "odds_snapshots",
    "results_cache_dir": "results_cache",
    "alpha_params_file": "alpha_params.json",
    "bankroll_state_file": "bankroll_state.json",
    "config_file": "config.json",
    "log_dir": "logs",

    # === スクレイピング ===
    "scrape_timeout": 10,
    "scrape_retries": 3,
    "scrape_delay": 0.3,
    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",

    # === デバッグ ===
    "debug": False,
    "save_html_snapshots": True,
    "verbose_alpha": False,
}

CONFIG_FILE = "config.json"


def load_config() -> dict:
    """
    設定ロード。優先順: 環境変数 > config.json > デフォルト
    環境変数は RTPT_<KEY> の形式（例: RTPT_INITIAL_BANKROLL=5000）
    """
    config = dict(DEFAULTS)

    # config.json からロード
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                file_config = json.load(f)
            config.update(file_config)
        except (json.JSONDecodeError, IOError) as e:
            print(f"Warning: config.json の読み込みに失敗: {e}")

    # 環境変数からオーバーライド
    for key in DEFAULTS:
        env_key = f"RTPT_{key.upper()}"
        env_val = os.environ.get(env_key)
        if env_val is not None:
            # 型変換
            default_type = type(DEFAULTS[key])
            try:
                if default_type == bool:
                    config[key] = env_val.lower() in ('true', '1', 'yes')
                elif default_type == int:
                    config[key] = int(env_val)
                elif default_type == float:
                    config[key] = float(env_val)
                else:
                    config[key] = env_val
            except (ValueError, TypeError):
                pass

    return config


def save_config(config: dict):
    """現在の設定をconfig.jsonに保存"""
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


# ============================================================
# ロギング設定
# ============================================================
def setup_logging(config: dict = None):
    """
    アプリケーション全体のロギングを初期化。
    - コンソール: INFO以上
    - ファイル: DEBUG以上（日次ローテーション）
    - エラーファイル: WARNING以上
    """
    if config is None:
        config = load_config()

    log_dir = config.get("log_dir", "logs")
    os.makedirs(log_dir, exist_ok=True)

    root = logging.getLogger("rtpt")
    root.setLevel(logging.DEBUG if config.get("debug") else logging.INFO)

    # 既存ハンドラをクリア（Streamlitの再実行対策）
    root.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    # コンソール
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    # 日次ローテーションファイル
    today = datetime.now().strftime("%Y%m%d")
    fh = logging.handlers.TimedRotatingFileHandler(
        os.path.join(log_dir, "rtpt.log"),
        when="midnight",
        backupCount=30,
        encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # エラー専用ファイル
    eh = logging.FileHandler(
        os.path.join(log_dir, "rtpt_errors.log"),
        encoding="utf-8"
    )
    eh.setLevel(logging.WARNING)
    eh.setFormatter(fmt)
    root.addHandler(eh)

    root.info(f"Logging initialized (debug={config.get('debug')})")
    return root


# ============================================================
# CLI: 設定確認・生成
# ============================================================
if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "init":
        save_config(DEFAULTS)
        print(f"config.json を生成しました（デフォルト値）")
    elif len(sys.argv) > 1 and sys.argv[1] == "show":
        config = load_config()
        print(json.dumps(config, ensure_ascii=False, indent=2))
    else:
        print("Usage:")
        print("  python config.py init   — config.json をデフォルト値で生成")
        print("  python config.py show   — 現在の設定を表示")
