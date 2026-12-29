import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, time, timedelta, timezone

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
import yfinance as yf
from groq import Groq
from streamlit_autorefresh import st_autorefresh

# --- 1. CONFIG & SETTINGS ---
st.set_page_config(page_title="PAICHI AI TRADING v16.2", layout="wide")

GST = timezone(timedelta(hours=4))
IST = timezone(timedelta(hours=5, minutes=30))
DB_FILE = "paichi_terminal_v16.db"
NIFTY_LOT_SIZE = 75
UPSTOX_BASIC_ORDER_FEE = 20.0  # ₹20 per order (round-trip ≈ ₹40)

TELEGRAM_BOT_TOKEN = st.secrets.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = st.secrets.get("TELEGRAM_CHAT_ID", "")
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY", "")
TEXT_GROQ_MODEL = st.secrets.get("GROQ_MODEL", "openai/gpt-oss-120b")

USERS = dict(
    st.secrets.get(
        "TERMINAL_USERS",
        {
            "faisal": "faisal147",
            "shabana": "shabana123",
            "admin": "paichi786",
        },
    )
)

MARKET_MAP = {
    "NIFTY": "^NSEI",
    "NIFTY 50": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "BANK NIFTY": "^NSEBANK",
    "FINNIFTY": "NIFTY_FIN_SERVICE.NS",
    "SENSEX": "^BSESN",
    "INDIA VIX": "^INDIAVIX",
    "CRUDEOIL": "CL=F",
    "CRUDE OIL": "CL=F",
    "CRUDOIL": "CL=F",
    "WTI": "CL=F",
    "BRENT": "BZ=F",
    "GOLD": "GC=F",
    "SILVER": "SI=F",
    "NATURAL GAS": "NG=F",
    "USDINR": "USDINR=X",
    "AEDINR": "AEDINR=X",
}


# --- 2. DATABASE & PERMANENT MEMORY ---
def init_db():
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS journal_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            user_name TEXT NOT NULL,
            asset TEXT NOT NULL,
            setup_model TEXT DEFAULT 'Manual / AI Setup',
            option_bias TEXT DEFAULT 'CE',
            entry_price REAL NOT NULL,
            sl_price REAL DEFAULT 0,
            target_price REAL DEFAULT 0,
            qty INTEGER DEFAULT 75,
            exit_price REAL,
            pnl REAL DEFAULT 0,
            followed_rules TEXT DEFAULT 'YES',
            status TEXT DEFAULT 'OPEN',
            notes TEXT DEFAULT ''
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_agent_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            user_name TEXT NOT NULL,
            query TEXT NOT NULL,
            answer TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def clean_markdown_text(text: str) -> str:
    text = re.sub(r"-{4,}", "---", text or "")
    text = re.sub(r"_{4,}", "---", text)
    return text.strip()


def save_ai_history(user_name: str, query: str, answer: str):
    now_str = datetime.now(IST).strftime("%Y-%m-%d %I:%M %p IST")
    clean_ans = clean_markdown_text(answer)
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO ai_agent_history (created_at, user_name, query, answer)
        VALUES (?, ?, ?, ?)
        """,
        (now_str, user_name, query, clean_ans),
    )
    conn.commit()
    conn.close()


def get_ai_history(user_name: str, limit: int = 10) -> list:
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, created_at, query, answer
        FROM ai_agent_history
        WHERE user_name = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (user_name, limit),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def add_journal_trade(
    user_name,
    asset,
    setup_model,
    option_bias,
    entry_price,
    sl_price,
    target_price,
    qty,
    followed_rules,
    notes,
):
    today_ist = datetime.now(IST).strftime("%Y-%m-%d")
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO journal_trades (
            trade_date, user_name, asset, setup_model, option_bias,
            entry_price, sl_price, target_price, qty, followed_rules, status, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
    """,
        (
            today_ist,
            user_name,
            asset,
            setup_model,
            option_bias,
            entry_price,
            sl_price,
            target_price,
            qty,
            followed_rules,
            notes,
        ),
    )
    conn.commit()
    conn.close()


def close_journal_trade(trade_id: int, exit_price: float) -> float:
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("SELECT entry_price, qty FROM journal_trades WHERE id = ?", (trade_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return 0.0
    entry_p, qty = float(row[0]), int(row[1])
    pnl = (exit_price - entry_p) * qty
    cur.execute(
        """
        UPDATE journal_trades
        SET exit_price = ?, pnl = ?, status = 'CLOSED'
        WHERE id = ?
    """,
        (exit_price, pnl, trade_id),
    )
    conn.commit()
    conn.close()
    return pnl


def get_journal_df() -> pd.DataFrame:
    conn = sqlite3.connect(DB_FILE)
    df = pd.read_sql_query("SELECT * FROM journal_trades ORDER BY id DESC", conn)
    conn.close()
    return df


def estimate_basic_net_pnl(gross_pnl: float, orders: int = 2) -> float:
    return gross_pnl - (UPSTOX_BASIC_ORDER_FEE * orders) - (abs(gross_pnl) * 0.001)


def get_kill_switch_status() -> bool:
    today_key = datetime.now(IST).strftime("%Y-%m-%d")
    return os.path.exists(f"killswitch_{today_key}.txt")


def set_kill_switch(active: bool):
    today_key = datetime.now(IST).strftime("%Y-%m-%d")
    fname = f"killswitch_{today_key}.txt"
    if active:
        with open(fname, "w", encoding="utf-8") as f:
            f.write("LOCKED")
    elif os.path.exists(fname):
        os.remove(fname)


# --- 3. SESSION, EXPIRY & A+ FILTER ---
def get_market_session_status(now_ist: datetime, atr_val: float, spot_price: float) -> dict:
    t = now_ist.time()
    weekday = now_ist.weekday()
    atr_pct = (atr_val / spot_price * 100) if spot_price > 0 else 0.0

    if weekday >= 5:
        status, banner_type = "Weekend / Market Closed", "info"
        msg = "ഇന്ന് വീക്കെൻഡ് ആയതിനാൽ മാർക്കറ്റ് അവധിയാണ്."
    elif time(9, 15) <= t <= time(9, 30):
        status, banner_type = "Opening Volatility", "warning"
        msg = "⚠️ ഓപ്പണിംഗ് വോളാറ്റിലിറ്റി: ആദ്യ 15 മിനിറ്റിൽ സ്പൈക്കുകൾ വരാം."
    elif time(9, 30) < t <= time(15, 30):
        status, banner_type = "Active Market Session", "success"
        msg = "✅ മാർക്കറ്റ് സെഷൻ സജീവം: SL & One-Day One Trade പാലിക്കുക."
    else:
        status, banner_type = "After-Hours", "info"
        msg = "🕒 മാർക്കറ്റ് സമയത്തിന് പുറത്താണ്. ജേണലും AI റിവ്യൂവും പരിശോധിക്കാം."

    if weekday == 3 and t >= time(14, 0):
        msg += " | ⏳ Expiry Theta Decay Alert (2 PM+)"
    if atr_pct >= 0.25 and weekday < 5:
        msg += f" | 🔥 High ATR ({atr_val:.1f} pts / {atr_pct:.2f}%)"
    return {"status": status, "banner_type": banner_type, "message": msg}


def apply_aplus_filter(raw_signal: str, price: float, rsi: float, ind: dict, strict_mode: bool) -> tuple[str, str]:
    if not strict_mode:
        return raw_signal, "Standard AI filter"
    bull_votes = sum([
        price >= ind["vwap"],
        ind["ema9"] >= ind["ema21"],
        ind["trend"] == 1,
        45 <= rsi <= 72,
    ])
    bear_votes = sum([
        price <= ind["vwap"],
        ind["ema9"] <= ind["ema21"],
        ind["trend"] == -1,
        28 <= rsi <= 58,
    ])
    if raw_signal == "BUY" and bull_votes >= 3:
        return "BUY", f"A+ Bullish ({bull_votes}/4 checks)"
    if raw_signal == "SELL" and bear_votes >= 3:
        return "SELL", f"A+ Bearish ({bear_votes}/4 checks)"
    return "WAIT", f"A+ Filter Hold (Bull {bull_votes}/4, Bear {bear_votes}/4)"


def calc_position_size(max_loss_inr: float, sl_points: float, lot_size: int = NIFTY_LOT_SIZE) -> dict:
    risk_per_lot = max(sl_points, 1.0) * lot_size
    lots = max(1, int(max_loss_inr // risk_per_lot))
    qty = lots * lot_size
    est_target_pts = sl_points * 2.0
    return {
        "lots": lots,
        "qty": qty,
        "risk_inr": lots * risk_per_lot,
        "reward_inr": lots * est_target_pts * lot_size,
        "target_pts": est_target_pts,
    }


# --- 4. DESIGN ---
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Poppins:wght@400;600;700;800&display=swap');
    html, body, [class*="css"] { font-family: 'Poppins', sans-serif !important; }
    .stApp { background: linear-gradient(135deg, #120624, #260947, #0B0F19); color: #fff; }
    [data-testid="stSidebar"] { background: rgba(10, 12, 24, 0.92) !important; border-right: 1px solid rgba(255, 215, 0, 0.2); }
    .stButton>button {
        background: linear-gradient(135deg, #FFD700, #FF9900);
        color: #000 !important; border-radius: 12px; font-weight: 700 !important;
        width: 100%; height: 46px; font-size: 15px; border: none;
    }
    .terminal-banner {
        background: linear-gradient(135deg, rgba(255, 215, 0, 0.14), rgba(138, 43, 226, 0.12));
        padding: 18px; border-radius: 18px; border: 1px solid rgba(255, 215, 0, 0.3);
        border-left: 8px solid #FFD700; margin-bottom: 16px; text-align: center;
    }
    .signal-card {
        background: linear-gradient(160deg, rgba(255, 255, 255, 0.08), rgba(255, 255, 255, 0.02));
        padding: 20px; border-radius: 20px; border: 2px solid rgba(255, 215, 0, 0.35);
        text-align: center; margin-bottom: 16px;
    }
    .level-pill {
        display: inline-block; background: rgba(255, 255, 255, 0.08);
        padding: 4px 10px; border-radius: 8px; font-size: 12px; margin: 3px; color: #E2E8F0;
    }
    h1, h2, h3, p, label { color: white !important; }
    </style>
""",
    unsafe_allow_html=True,
)

for key, default in [
    ("auth", False),
    ("user", ""),
    ("current_mode", "📊 Signals"),
    ("auto_refresh_enabled", False),
    ("use_ai_signal_in_advisor", False),
    ("last_entry_plan", None),
    ("auto_tg_alerts", True),
    ("aplus_strict", True),
    ("daily_max_loss", 1500.0),
    ("daily_target_profit", 3000.0),
    ("last_tg_signal_key", ""),
    ("news_list", []),
]:
    if key not in st.session_state:
        st.session_state[key] = default


# --- 5. TELEGRAM & INDICATORS ---
def send_telegram_alert(message_text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message_text,
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        return r.status_code == 200
    except Exception:
        return False


def calculate_supertrend(df: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    data = df.copy()
    data["H-L"] = data["High"] - data["Low"]
    data["H-PC"] = (data["High"] - data["Close"].shift(1)).abs()
    data["L-PC"] = (data["Low"] - data["Close"].shift(1)).abs()
    data["TR"] = data[["H-L", "H-PC", "L-PC"]].max(axis=1)
    data["ATR_ST"] = data["TR"].rolling(window=period).mean()
    data["Basic_Upper"] = (data["High"] + data["Low"]) / 2 + (multiplier * data["ATR_ST"])
    data["Basic_Lower"] = (data["High"] + data["Low"]) / 2 - (multiplier * data["ATR_ST"])
    data["Final_Upper"] = data["Basic_Upper"].bfill().fillna(data["Close"])
    data["Final_Lower"] = data["Basic_Lower"].bfill().fillna(data["Close"])
    data["SuperTrend"] = data["Close"].astype(float)
    data["Trend"] = 1

    for i in range(1, len(data)):
        prev_upper = float(data["Final_Upper"].iloc[i - 1])
        prev_lower = float(data["Final_Lower"].iloc[i - 1])
        prev_trend = int(data["Trend"].iloc[i - 1])
        curr_close = float(data["Close"].iloc[i])
        curr_upper, curr_lower = data["Basic_Upper"].iloc[i], data["Basic_Lower"].iloc[i]
        if pd.isna(curr_upper) or pd.isna(curr_lower):
            data.iloc[i, data.columns.get_loc("Trend")] = prev_trend
            data.iloc[i, data.columns.get_loc("SuperTrend")] = data["SuperTrend"].iloc[i - 1]
            continue
        cu, cl = float(curr_upper), float(curr_lower)
        trend = 1 if curr_close > prev_upper else (-1 if curr_close < prev_lower else prev_trend)
        fl = max(cl, prev_lower) if trend == 1 else cl
        fu = min(cu, prev_upper) if trend == -1 else cu
        data.iloc[i, data.columns.get_loc("Trend")] = trend
        data.iloc[i, data.columns.get_loc("Final_Lower")] = fl
        data.iloc[i, data.columns.get_loc("Final_Upper")] = fu
        data.iloc[i, data.columns.get_loc("SuperTrend")] = fl if trend == 1 else fu
    return data


def calculate_extra_indicators(df: pd.DataFrame) -> dict:
    data = df.copy()
    data["EMA9"] = data["Close"].ewm(span=9, adjust=False).mean()
    data["EMA21"] = data["Close"].ewm(span=21, adjust=False).mean()
    vol = data["Volume"].replace(0, np.nan)
    typical_pv = ((data["High"] + data["Low"] + data["Close"]) / 3) * vol
    data["VWAP"] = (typical_pv.cumsum() / vol.cumsum()).ffill().fillna(data["Close"])
    data = calculate_supertrend(data)
    sma20 = data["Close"].rolling(window=20).mean()
    std20 = data["Close"].rolling(window=20).std()
    data["BB_Upper"], data["BB_Lower"] = sma20 + 2 * std20, sma20 - 2 * std20
    tr = pd.concat(
        [
            data["High"] - data["Low"],
            (data["High"] - data["Close"].shift()).abs(),
            (data["Low"] - data["Close"].shift()).abs(),
        ],
        axis=1,
    ).max(axis=1)
    data["ATR14"] = tr.rolling(window=14).mean()
    latest = data.iloc[-1]
    c = float(latest["Close"])
    return {
        "ema9": float(latest["EMA9"]) if pd.notna(latest["EMA9"]) else c,
        "ema21": float(latest["EMA21"]) if pd.notna(latest["EMA21"]) else c,
        "vwap": float(latest["VWAP"]) if pd.notna(latest["VWAP"]) else c,
        "supertrend": float(latest["SuperTrend"]) if pd.notna(latest["SuperTrend"]) else c,
        "trend": int(latest["Trend"]) if pd.notna(latest["Trend"]) else 1,
        "bb_upper": float(latest["BB_Upper"]) if pd.notna(latest["BB_Upper"]) else c,
        "bb_lower": float(latest["BB_Lower"]) if pd.notna(latest["BB_Lower"]) else c,
        "atr": float(latest["ATR14"]) if pd.notna(latest["ATR14"]) else 25.0,
        "df": data,
    }


# --- 6. NEWS, AI & TOOL AGENT ---
@st.cache_data(ttl=300)
def get_market_news():
    try:
        url = "https://news.google.com/rss/search?q=Nifty+OR+Sensex+OR+Indian+Stock+Market&hl=en-IN&gl=IN&ceid=IN:en"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        out = []
        for item in root.findall("./channel/item")[:5]:
            t, l = item.find("title"), item.find("link")
            d = item.find("pubDate")
            if t is not None and l is not None:
                dt_s = d.text if d is not None else ""
                try:
                    dt_s = pd.to_datetime(dt_s).strftime("%d %b %Y %I:%M %p")
                except Exception:
                    pass
                out.append({"title": t.text, "link": l.text, "date": dt_s})
        return out
    except Exception:
        return []


def get_groq_client():
    if not GROQ_API_KEY:
        return None
    return Groq(api_key=GROQ_API_KEY)


def get_news_sentiment(news_list):
    client = get_groq_client()
    if not news_list or not client:
        return "Neutral"
    titles = "\n".join([f"- {n['title']}" for n in news_list])
    try:
        r = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": f"Market sentiment in 1 short Malayalam sentence:\n{titles}"}],
            max_tokens=90,
        )
        return (r.choices[0].message.content or "Neutral").strip()
    except Exception:
        return "Neutral"


def get_ai_trading_signal(asset_name, last_price, rsi, pivot, s1, r1, prev_close, ind):
    client = get_groq_client()
    if not client:
        return None
    prompt = (
        f"Analyze {asset_name} at {last_price:.2f}, RSI {rsi:.1f}, Pivot {pivot:.2f}, S1 {s1:.2f}, R1 {r1:.2f}, "
        f"EMA9 {ind['ema9']:.2f}, EMA21 {ind['ema21']:.2f}, VWAP {ind['vwap']:.2f}, ST {ind['supertrend']:.2f}. "
        f'Reply ONLY JSON: {{"signal":"WAIT","sl":{s1:.2f},"target":{r1:.2f},"reason":"Malayalam max 12 words"}}'
    )
    try:
        raw = (
            client.chat.completions.create(
                model=TEXT_GROQ_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=150,
                temperature=0.2,
            )
            .choices[0]
            .message.content
            or ""
        ).strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        return json.loads(m.group(0)) if m else None
    except Exception:
        return None


def get_ai_mistake_review(trades_df: pd.DataFrame) -> str:
    if trades_df.empty:
        return "ഇതുവരെ ജേണലിൽ ട്രേഡുകളൊന്നുമില്ല."
    closed = trades_df[trades_df["status"] == "CLOSED"]
    gross_sum = float(closed["pnl"].sum()) if not closed.empty else 0.0
    net_sum = estimate_basic_net_pnl(gross_sum)
    client = get_groq_client()
    if not client:
        return f"* **Gross P&L:** ₹{gross_sum:,.2f} | **Est. Net (Basic):** ₹{net_sum:,.2f}"
    try:
        r = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": f"Review trades in 3 Malayalam bullets (include Gross ₹{gross_sum:.0f}, Est Net ₹{net_sum:.0f}): {trades_df.head(10).to_dict(orient='records')}",
                }
            ],
            max_tokens=260,
        )
        return (r.choices[0].message.content or "").strip()
    except Exception as e:
        return f"Review error: {e}"


@st.cache_data(ttl=120)
def get_market_quote(ticker: str) -> dict:
    """സ്റ്റോക്ക്, ഇൻഡക്സ്, കമ്മോഡിറ്റി എന്നിവയുടെ യഥാർത്ഥ വിലയും ഇൻഡിക്കേറ്ററുകളും കണക്കാക്കുന്നു."""
    clean = ticker.strip().upper()
    symbol = MARKET_MAP.get(clean, clean)

    stock = yf.Ticker(symbol)
    df = stock.history(period="5d", interval="5m")
    if df.empty or len(df) < 20:
        df = stock.history(period="1mo", interval="1d")

    if df.empty:
        return {"input": ticker, "symbol": symbol, "error": "ഡാറ്റ ലഭ്യമല്ല", "decision": "HOLD"}

    last_close = float(df["Close"].iloc[-1])
    prev_close = float(df["Close"].iloc[-2]) if len(df) >= 2 else last_close
    chg_pct = ((last_close - prev_close) / prev_close * 100) if prev_close else 0.0

    delta = df["Close"].diff()
    gain = delta.where(delta > 0, 0.0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
    rsi = 100.0 if float(loss.iloc[-1]) == 0 else 100.0 - (100.0 / (1.0 + float(gain.iloc[-1]) / float(loss.iloc[-1])))
    if np.isnan(rsi):
        rsi = 50.0

    ind = calculate_extra_indicators(df) if len(df) >= 22 and "Volume" in df.columns else {
        "ema9": float(df["Close"].ewm(span=9, adjust=False).mean().iloc[-1]),
        "ema21": float(df["Close"].ewm(span=21, adjust=False).mean().iloc[-1]),
        "vwap": last_close,
        "supertrend": last_close,
        "trend": 1 if last_close >= prev_close else -1,
        "atr": float((df["High"] - df["Low"]).tail(14).mean()),
    }

    bull_checks = sum([
        last_close >= ind["vwap"],
        ind["ema9"] >= ind["ema21"],
        ind["trend"] == 1,
        45 <= rsi <= 72,
    ])
    bear_checks = sum([
        last_close <= ind["vwap"],
        ind["ema9"] <= ind["ema21"],
        ind["trend"] == -1,
        28 <= rsi <= 58,
    ])

    if bull_checks >= 3 and bull_checks > bear_checks:
        decision = "BUY"
    elif bear_checks >= 3 and bear_checks > bull_checks:
        decision = "SELL"
    else:
        decision = "HOLD"

    currency = (
        "INR"
        if symbol.startswith("^NSE") or symbol.startswith("^BSE") or symbol.endswith(".NS")
        else "USD"
    )

    return {
        "input": ticker,
        "symbol": symbol,
        "current_price": round(last_close, 2),
        "previous_close": round(prev_close, 2),
        "chg_pct": round(chg_pct, 2),
        "ema9": round(ind["ema9"], 2),
        "ema21": round(ind["ema21"], 2),
        "vwap": round(ind["vwap"], 2),
        "supertrend": round(ind["supertrend"], 2),
        "rsi14": round(rsi, 1),
        "atr14": round(ind["atr"], 2),
        "bull_checks": f"{bull_checks}/4",
        "bear_checks": f"{bear_checks}/4",
        "decision": decision,
        "currency": currency,
    }


def format_direct_quote_fallback(quote: dict, note: str = "") -> str:
    if quote.get("error"):
        return f"⚠️ **DECISION: HOLD** — `{quote.get('symbol')}`: {quote.get('error')}"
    header = f"{note}\n\n" if note else ""
    return (
        f"{header}**DECISION: {quote.get('decision', 'HOLD')}**\n"
        f"- Symbol: `{quote.get('symbol')}` ({quote.get('currency')})\n"
        f"- Price: `{quote.get('current_price')}` ({quote.get('chg_pct'):+.2f}%) | Prev: `{quote.get('previous_close')}`\n"
        f"- EMA9 / EMA21: `{quote.get('ema9')}` / `{quote.get('ema21')}`\n"
        f"- VWAP: `{quote.get('vwap')}` | SuperTrend: `{quote.get('supertrend')}`\n"
        f"- RSI(14): `{quote.get('rsi14')}` | ATR(14): `{quote.get('atr14')}`\n"
        f"- Votes: Bull `{quote.get('bull_checks')}` | Bear `{quote.get('bear_checks')}`\n\n"
        f"പഠനത്തിനുള്ള സിഗ്നൽ ചെക്ക്‌ലിസ്റ്റ് മാത്രം; അന്തിമ തീരുമാനം നിങ്ങളുടേതാണ്."
    )


MARKET_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_market_quote",
            "description": "സ്റ്റോക്ക്, ഇൻഡക്സ് (NIFTY, BANKNIFTY, SENSEX), അല്ലെങ്കിൽ കമ്മോഡിറ്റി (CRUDEOIL, GOLD) ഡാറ്റയും തീരുമാനവും എടുക്കുക.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string", "description": "സിംബൽ അല്ലെങ്കിൽ പേര്"}
                },
                "required": ["ticker"],
            },
        },
    }
]


def run_stock_ai_agent(user_query: str, risk_context: str = "") -> str:
    client = get_groq_client()
    quote = get_market_quote(user_query)

    if not client:
        return format_direct_quote_fallback(
            quote,
            note="⚠️ `GROQ_API_KEY` സജ്ജീകരിച്ചിട്ടില്ല. നേരിട്ടുള്ള മാർക്കറ്റ് ഡാറ്റ:",
        )

    system_prompt = (
        "ചോദ്യം ചോദിക്കരുത്. ടൂളിൽ നിന്ന് കിട്ടിയ കൃത്യമായ അക്കങ്ങൾ മാത്രം ഉപയോഗിക്കുക; "
        "ഇല്ലാത്ത MA, RBI നിരക്ക്, വാർത്തകൾ എന്നിവ ഊഹിക്കരുത്. "
        "ആദ്യ വരിയിൽ തന്നെ **DECISION: BUY / SELL / HOLD** എന്ന് വ്യക്തമായി എഴുതുക. "
        "തുടർന്ന് വില, EMA9/21, VWAP, SuperTrend, RSI, ATR, റിസ്ക് ചെക്ക്‌ലിസ്റ്റ് എന്നിവ ചെറിയ ബുള്ളറ്റുകളിൽ നൽകുക. "
        "അവസാന വരി: 'പഠനത്തിനുള്ള സിഗ്നൽ ചെക്ക്‌ലിസ്റ്റ് മാത്രം; അന്തിമ തീരുമാനം നിങ്ങളുടേതാണ്.'"
    )
    if risk_context:
        system_prompt += f"\nറിസ്ക് നിയമങ്ങൾ: {risk_context}"

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_query},
    ]
    try:
        response = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=messages,
            tools=MARKET_TOOLS,
            tool_choice="auto",
            temperature=0.0,
        )
        response_message = response.choices[0].message
        tool_calls = response_message.tool_calls
        if tool_calls:
            messages.append(response_message)
            for tool_call in tool_calls:
                args = json.loads(tool_call.function.arguments or "{}")
                ticker = args.get("ticker", user_query)
                q = get_market_quote(ticker=ticker)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "name": tool_call.function.name,
                        "content": json.dumps(q),
                    }
                )
            final_response = client.chat.completions.create(
                model=TEXT_GROQ_MODEL,
                messages=messages,
                temperature=0.0,
            )
            return clean_markdown_text(final_response.choices[0].message.content or "")
        return clean_markdown_text(response_message.content or "")
    except Exception as e:
        err_str = str(e)
        if "429" in err_str or "rate_limit" in err_str.lower():
            return format_direct_quote_fallback(
                quote,
                note="⚠️ Groq Daily Limit തീർന്നു (429). നേരിട്ടുള്ള മാർക്കറ്റ് ഡാറ്റ:",
            )
        return format_direct_quote_fallback(
            quote,
            note=f"⚠️ AI താൽക്കാലികമായി ലഭ്യമല്ല ({err_str[:80]}). നേരിട്ടുള്ള ഡാറ്റ:",
        )


def generate_pre_market_briefing() -> str:
    tickers = {
        "NIFTY_PREV": "^NSEI",
        "INDIA_VIX": "^INDIAVIX",
        "SP500": "^GSPC",
        "CRUDE_OIL": "CL=F",
        "GOLD": "GC=F",
        "USDINR": "USDINR=X",
    }
    snapshot = {}
    for label, sym in tickers.items():
        try:
            hist = yf.Ticker(sym).history(period="2d")
            if len(hist) >= 2:
                prev_c = float(hist["Close"].iloc[-2])
                curr_c = float(hist["Close"].iloc[-1])
                chg = ((curr_c - prev_c) / prev_c) * 100
                snapshot[label] = f"{curr_c:.2f} ({chg:+.2f}%)"
            elif len(hist) == 1:
                snapshot[label] = f"{float(hist['Close'].iloc[-1]):.2f}"
            else:
                snapshot[label] = "N/A"
        except Exception:
            snapshot[label] = "N/A"

    news = get_market_news()
    headlines = "\n".join([f"- {n['title']}" for n in news[:4]]) if news else "പ്രത്യേക വാർത്തകളില്ല"

    header = f"🌅 PAICHI PRE-MARKET BRIEFING\n📅 {datetime.now(IST).strftime('%d %b %Y | %I:%M %p IST')}\n\n"
    snap_lines = "\n".join([f"• {k}: {v}" for k, v in snapshot.items()])

    client = get_groq_client()
    if not client:
        return (
            f"{header}⚠️ GROQ_API_KEY സെറ്റ് ചെയ്തിട്ടില്ല. നേരിട്ടുള്ള Snapshot:\n"
            f"{snap_lines}\n\n📰 വാർത്തകൾ:\n{headlines}"
        )

    prompt = f"""
    നീ ഒരു പ്രൊഫഷണൽ Pre-Market ട്രേഡിംഗ് കോച്ചാണ്. താഴെ നൽകിയ ഡാറ്റ പരിശോധിച്ച് ഇന്നത്തെ ഇന്ത്യൻ മാർക്കറ്റ് (Nifty/BankNifty) എങ്ങനെയായിരിക്കുമെന്ന് മലയാളത്തിൽ ചുരുക്കി പറയുക.

    Market Data: {json.dumps(snapshot)}
    Top News:
    {headlines}

    താഴെ പറയുന്ന 4 പോയിന്റുകളായി മാത്രം ഉത്തരം നൽകുക (Telegram-ൽ വായിക്കാൻ പാകത്തിന് ചുരുക്കി എഴുതുക):
    1. 🌍 Global & Crude Cues (പോസിറ്റീവ് / നെഗറ്റീവ് / സൈഡ്‌വേസ്)
    2. ⚡ Volatility & VIX Check (ലോട്ട് സൈസ് സാധാരണ പോലെ മതിയോ അതോ കുറയ്ക്കണോ?)
    3. 📰 Key News Impact (ശ്രദ്ധിക്കേണ്ട വാർത്തകൾ)
    4. 🎯 Today's Discipline Rule (ഇന്നത്തെ പ്രധാന ട്രേഡിംഗ് നിയമം)
    """
    try:
        res = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=350,
            temperature=0.3,
        )
        briefing_text = clean_markdown_text(res.choices[0].message.content or "")
        return header + briefing_text
    except Exception as e:
        err_str = str(e)
        note = "Groq Daily Limit തീർന്നു (429)." if ("429" in err_str or "rate_limit" in err_str.lower()) else f"Pre-market error: {err_str[:80]}"
        return (
            f"{header}⚠️ {note} നേരിട്ടുള്ള Snapshot:\n"
            f"{snap_lines}\n\n📰 വാർത്തകൾ:\n{headlines}"
        )


@st.cache_data(ttl=180)
def get_market_advisor(selected_symbols: dict, strict_mode: bool, use_ai: bool = False) -> list:
    results = []
    for name, sym in selected_symbols.items():
        try:
            df = yf.Ticker(sym).history(period="5d", interval="5m")
            if df.empty or len(df) < 22:
                continue
            last_p, prev_close = float(df["Close"].iloc[-1]), float(df["Close"].iloc[-2])
            h, l = float(df["High"].tail(75).max()), float(df["Low"].tail(75).min())
            pivot = (h + l + prev_close) / 3
            r1, s1 = (2 * pivot) - l, (2 * pivot) - h
            delta = df["Close"].diff()
            gain = delta.where(delta > 0, 0.0).rolling(14).mean()
            loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
            rsi = 100.0 if float(loss.iloc[-1]) == 0 else 100.0 - (100.0 / (1.0 + float(gain.iloc[-1]) / float(loss.iloc[-1])))
            ind = calculate_extra_indicators(df)
            ai_dec = get_ai_trading_signal(name, last_p, rsi, pivot, s1, r1, prev_close, ind) if use_ai else None
            if isinstance(ai_dec, dict):
                raw_sig = str(ai_dec.get("signal", "WAIT")).upper()
                reason = str(ai_dec.get("reason", "AI check"))
                sl_val = float(ai_dec.get("sl", s1))
                tgt_val = float(ai_dec.get("target", r1))
            else:
                raw_sig = "BUY" if (last_p > pivot and ind["ema9"] > ind["ema21"] and rsi > 55) else ("SELL" if (last_p < pivot and ind["ema9"] < ind["ema21"] and rsi < 45) else "WAIT")
                reason, sl_val, tgt_val = "Rule-based check", s1, r1
            signal, filter_note = apply_aplus_filter(raw_sig, last_p, rsi, ind, strict_mode)
            color, icon = ("#00FF88", "🚀") if signal == "BUY" else ("#FF4B4B", "📉") if signal == "SELL" else ("#FFD700", "⚖️")
            chg_pct = ((last_p - prev_close) / prev_close) * 100 if prev_close else 0.0
            results.append({
                "name": name, "symbol": sym, "price": last_p, "chg_pct": chg_pct,
                "signal": signal, "filter_note": filter_note, "reason": reason,
                "rsi": rsi, "pivot": pivot, "s1": s1, "r1": r1, "sl": sl_val, "target": tgt_val,
                "color": color, "icon": icon, "indicators": ind, "history": ind["df"].tail(60).reset_index(),
            })
        except Exception:
            continue
    return results


# --- 7. MAIN APP ---
init_db()
if not st.session_state.auth:
    st.markdown('<div style="text-align:center; padding-top:50px;"><h1>🔐 PAICHI AI TRADING v16.2</h1></div>', unsafe_allow_html=True)
    _, col2, _ = st.columns([1, 2, 1])
    with col2:
        u = st.text_input("Username").strip().lower()
        p = st.text_input("Password", type="password")
        if st.button("LOGIN"):
            if USERS.get(u) == p:
                st.session_state.auth, st.session_state.user = True, u
                st.rerun()
            else:
                st.error("Access Denied!")
else:
    curr_user = st.session_state.user
    now_ist, now_gst = datetime.now(IST), datetime.now(GST)
    kill_locked = get_kill_switch_status()

    st.markdown(
        f'<div class="terminal-banner"><span style="font-size:23px;color:#FFD700;font-weight:800;">🚀 PAICHI AI TRADING v16.2</span><br>'
        f'<span style="font-size:13px;color:#E0B0FF;">{curr_user.capitalize()} | {now_ist.strftime("%d %b %Y %I:%M %p IST")} ({now_gst.strftime("%I:%M %p GST")})</span></div>',
        unsafe_allow_html=True,
    )

    app_mode = st.sidebar.radio(
        "Go to",
        ["📊 Signals", "📈 Chart", "📝 Journal", "🧮 Calculator", "🤖 AI Agent", "⚙️ Settings"],
    )
    st.session_state.current_mode = app_mode

    if app_mode == "📊 Signals" and st.session_state.auto_refresh_enabled:
        st_autorefresh(interval=300000, key="auto_refresh_signals")

    with st.sidebar:
        st.markdown("---")
        news_list = get_market_news()
        st.session_state.news_list = news_list
        for n in news_list:
            st.markdown(
                f'<div style="background:rgba(255,255,255,0.05);padding:7px;border-radius:8px;margin-bottom:6px;"><a href="{n["link"]}" target="_blank" style="color:#00BFFF;font-size:12px;text-decoration:none;">{n["title"]}</a></div>',
                unsafe_allow_html=True,
            )

    markets = get_market_advisor(
        {"Nifty 50": "^NSEI"},
        st.session_state.aplus_strict,
        use_ai=st.session_state.use_ai_signal_in_advisor,
    )
    if app_mode not in ("🧮 Calculator", "🤖 AI Agent"):
        if not markets:
            st.warning("No market data.")
            st.stop()
        chosen = markets[0]
        ind = chosen["indicators"]
        hist_df = chosen["history"]
        time_col = "Datetime" if "Datetime" in hist_df.columns else hist_df.columns[0]

        if kill_locked:
            st.error("🛑 Kill Switch ACTIVE — ഇന്നത്തേക്ക് ട്രേഡിംഗ് ലോക്ക് ചെയ്തിരിക്കുന്നു.")
        sess = get_market_session_status(now_ist, ind["atr"], chosen["price"])
        getattr(st, sess["banner_type"])(sess["message"])

    if app_mode == "📊 Signals":
        sl_pts = max(abs(chosen["price"] - chosen["sl"]), 15.0)
        pos = calc_position_size(st.session_state.daily_max_loss, sl_pts, NIFTY_LOT_SIZE)
        st.markdown(
            f'<div class="signal-card" style="border-color:{chosen["color"]} !important;">'
            f'<h3>{chosen["name"]}</h3>'
            f'<div style="color:{chosen["color"]} !important;font-size:40px;font-weight:800;">{chosen["icon"]} {chosen["signal"]}</div>'
            f'<div style="color:#FFD700 !important;font-size:30px;font-weight:700;">{chosen["price"]:,.2f} ({chosen["chg_pct"]:+.2f}%)</div>'
            f'<span class="level-pill">{chosen["filter_note"]}</span>'
            f'<span class="level-pill">VWAP: {ind["vwap"]:,.1f}</span>'
            f'<span class="level-pill">ST: {ind["supertrend"]:,.1f}</span>'
            f'<span class="level-pill">RSI: {chosen["rsi"]:.1f}</span><br>'
            f'<span class="level-pill">🛑 SL: {chosen["sl"]:,.1f}</span>'
            f'<span class="level-pill">🎯 1:2 Target: {chosen["price"] + pos["target_pts"] if chosen["signal"]=="BUY" else chosen["target"]:,.1f}</span>'
            f'<span class="level-pill">📦 Lots: {pos["lots"]} ({pos["qty"]} qty) | Est Reward: ₹{pos["reward_inr"]:,.0f}</span>'
            f'<p style="color:#FFD700;margin-top:8px;">🧠 {chosen["reason"]}</p></div>',
            unsafe_allow_html=True,
        )
        if st.session_state.news_list:
            st.info(f"📰 {get_news_sentiment(st.session_state.news_list)}")

        c1, c2 = st.columns(2)
        if c1.button("🌅 Send 9 AM Pre-Market Plan to Telegram"):
            msg = (
                f"🌅 Pre-Market Plan\n"
                f"S1: {chosen['s1']:.1f} | Pivot: {chosen['pivot']:.1f} | R1: {chosen['r1']:.1f}\n"
                f"Rule: 1-Day 1-Trade | Max Loss: ₹{st.session_state.daily_max_loss:.0f}"
            )
            st.success("Sent to Telegram!" if send_telegram_alert(msg) else "Configure TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID in Secrets.")
        if c2.button("📲 Send Signal Alert to Telegram"):
            msg = f"🚀 {chosen['name']}: {chosen['signal']} @ {chosen['price']:.2f} ({chosen['filter_note']})"
            st.success("Sent to Telegram!" if send_telegram_alert(msg) else "Configure TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID in Secrets.")

    elif app_mode == "📈 Chart":
        fig = go.Figure(data=[go.Candlestick(x=hist_df[time_col], open=hist_df["Open"], high=hist_df["High"], low=hist_df["Low"], close=hist_df["Close"])])
        for col, lbl, clr in [("EMA9", "EMA9", "#00BFFF"), ("EMA21", "EMA21", "#FFA500"), ("VWAP", "VWAP", "#FF00FF"), ("SuperTrend", "ST", "#FFD700")]:
            if col in hist_df.columns:
                fig.add_trace(go.Scatter(x=hist_df[time_col], y=hist_df[col], mode="lines", name=lbl, line=dict(color=clr, width=1.4)))
        fig.update_layout(xaxis_rangeslider_visible=False, template="plotly_dark", height=480)
        st.plotly_chart(fig, use_container_width=True)

    elif app_mode == "📝 Journal":
        j_df = get_journal_df()
        today_str = now_ist.strftime("%Y-%m-%d")
        today_cnt = int((j_df["trade_date"] == today_str).sum()) if not j_df.empty else 0
        st.caption(f"ഇന്നത്തെ ട്രേഡുകൾ: {today_cnt} / 1 (One-Day One Trade)")

        with st.form("log_form"):
            model = st.text_input("Setup", "A+ Setup")
            bias = st.selectbox("Bias", ["CE", "PE"])
            entry = st.number_input("Entry", min_value=0.01, value=float(chosen["price"]))
            qty = st.number_input("Qty", min_value=1, value=NIFTY_LOT_SIZE)
            if st.form_submit_button("💾 Log Trade"):
                if kill_locked or today_cnt >= 1:
                    st.error("ഇന്നത്തെ 1-ട്രേഡ് പരിധി / Kill Switch കാരണം ലോഗ് ചെയ്യാനാവില്ല.")
                else:
                    add_journal_trade(curr_user, chosen["name"], model, bias, float(entry), 0.0, 0.0, int(qty), "YES", "")
                    set_kill_switch(True)
                    st.success("Logged & Kill Switch locked for today!")
                    st.rerun()

        if not j_df.empty:
            open_df = j_df[j_df["status"] == "OPEN"]
            if not open_df.empty:
                with st.form("close_form"):
                    tid = st.selectbox("OPEN Trade ID", open_df["id"].tolist())
                    ex = st.number_input("Exit Price", min_value=0.01, value=float(chosen["price"]))
                    if st.form_submit_button("✅ Close Trade"):
                        gross = close_journal_trade(int(tid), float(ex))
                        st.success(f"Gross: ₹{gross:,.2f} | Est. Basic Net: ₹{estimate_basic_net_pnl(gross):,.2f}")
                        st.rerun()
            st.dataframe(j_df, use_container_width=True)

        if st.button("🔍 AI Review"):
            st.markdown(get_ai_mistake_review(j_df))

    elif app_mode == "🧮 Calculator":
        st.header("🧮 Signal Check & P&L Discipline Calculator")

        st.subheader("1. Manual Signal Check (EMA 20, VWAP, RSI)")
        default_price = float(markets[0]["price"]) if markets else 22500.0
        default_vwap = float(markets[0]["indicators"]["vwap"]) if markets else 22480.0
        default_rsi = int(round(markets[0]["rsi"])) if markets else 58

        c1, c2, c3 = st.columns(3)
        calc_price = c1.number_input("Current Price (₹)", min_value=0.0, value=default_price, step=5.0)
        calc_ema20 = c2.number_input("EMA 20 (₹)", min_value=0.0, value=default_price - 40.0, step=5.0)
        calc_vwap = c3.number_input("VWAP (₹)", min_value=0.0, value=default_vwap, step=5.0)
        calc_rsi = st.slider("RSI (14)", min_value=0, max_value=100, value=max(0, min(100, default_rsi)))

        if calc_price > calc_ema20 and calc_price > calc_vwap and 50 <= calc_rsi <= 70:
            st.success("Bias: Bullish (Support/VWAP-ന് മുകളിൽ)")
        elif calc_price < calc_ema20 and calc_price < calc_vwap and 30 <= calc_rsi <= 50:
            st.warning("Bias: Bearish (Support/VWAP-ന് താഴെ)")
        else:
            st.info("Bias: No Trade / Sideways (കാത്തിരിക്കുക)")

        st.subheader("2. Net P&L (Upstox ~₹20/order)")
        p1, p2 = st.columns(2)
        orders = p1.number_input("Total Orders (Buy + Sell)", min_value=0, value=2, step=1)
        gross_pnl = p2.number_input("Gross P&L (₹)", value=1500.0, step=50.0)
        brokerage = orders * UPSTOX_BASIC_ORDER_FEE
        net_pnl = estimate_basic_net_pnl(gross_pnl, int(orders))

        st.write(f"Estimated Brokerage: **₹{brokerage:.2f}** (₹20/order)")
        st.write(f"Estimated Net P&L (incl. ~0.1% charges): **₹{net_pnl:,.2f}**")

        st.subheader("3. Daily Kill Switch & Target Check")
        k1, k2 = st.columns(2)
        max_loss_calc = k1.number_input("Max Daily Loss Limit (₹)", min_value=0.0, value=float(st.session_state.daily_max_loss), step=100.0)
        target_profit_calc = k2.number_input("Daily Profit Target (₹)", min_value=0.0, value=float(st.session_state.daily_target_profit), step=100.0)

        if net_pnl <= -max_loss_calc:
            st.error("🛑 KILL SWITCH ACTIVE: Loss limit കഴിഞ്ഞു! ഇന്നത്തെ ട്രേഡിംഗ് നിർത്തുക.")
            if not kill_locked and st.button("🔒 Lock System Kill Switch Now"):
                set_kill_switch(True)
                st.rerun()
        elif net_pnl >= target_profit_calc:
            st.success("🎯 TARGET HIT: Profit target എത്തി! ഇന്നത്തെ ട്രേഡിംഗ് നിർത്തുക.")
            if not kill_locked and st.button("🔒 Lock Profit & Kill Switch Now"):
                set_kill_switch(True)
                st.rerun()
        else:
            st.info("Status: Trading Allowed (നിയമങ്ങൾ പാലിക്കുക)")

    elif app_mode == "🤖 AI Agent":
        st.subheader("🤖 PAICHI Groq Market AI Agent")

        # --- PRE-MARKET BRIEFING SECTION ---
        st.markdown("### 🌅 Pre-Market Briefing (8:45 AM IST / 7:15 AM GST)")
        col_pm1, col_pm2 = st.columns(2)
        if col_pm1.button("📋 Generate Pre-Market Plan"):
            with st.spinner("ഗ്ലോബൽ ഡാറ്റയും വാർത്തകളും വിശകലനം ചെയ്യുന്നു..."):
                report = generate_pre_market_briefing()
                st.session_state["pm_report"] = report
                save_ai_history(curr_user, "Pre-Market Briefing", report)

        if col_pm2.button("📲 Send Briefing to Telegram"):
            report = st.session_state.get("pm_report") or generate_pre_market_briefing()
            st.session_state["pm_report"] = report
            if send_telegram_alert(report):
                st.success("Pre-Market Briefing Telegram-ൽ അയച്ചു!")
            else:
                st.error("Telegram അയക്കാൻ സാധിച്ചില്ല. Secrets-ൽ TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID പരിശോധിക്കുക.")

        if "pm_report" in st.session_state:
            st.info(st.session_state["pm_report"])

        st.markdown("---")
        # --- EXISTING CHAT AGENT ---
        st.caption(f"Model: `{TEXT_GROQ_MODEL}` | സ്റ്റോക്കുകൾ, ഇൻഡക്സുകൾ (NIFTY, BANKNIFTY), ക്രൂഡ് ഓയിൽ, ഗോൾഡ് എന്നിവയെക്കുറിച്ച് ചോദിക്കാം.")
        q = st.text_input("നിങ്ങളുടെ ചോദ്യം നൽകുക (ഉദാ: NIFTY, CRUDEOIL ഇപ്പോഴത്തെ വിലയും അവസ്ഥയും എന്താണ്?)")
        if st.button("Ask AI Agent") and q:
            with st.spinner("Groq AI ഏജന്റ് വിവരങ്ങൾ ശേഖരിക്കുന്നു..."):
                risk_ctx = (
                    f"Max Daily Loss: ₹{st.session_state.daily_max_loss:.0f}, "
                    f"Target: ₹{st.session_state.daily_target_profit:.0f}, "
                    f"A+ Strict Mode: {st.session_state.aplus_strict}, "
                    f"Kill Switch: {'LOCKED' if kill_locked else 'OPEN'}"
                )
                ans = run_stock_ai_agent(q, risk_ctx)
                save_ai_history(curr_user, q, ans)

        history_rows = get_ai_history(curr_user, limit=10)
        if history_rows:
            latest_id, latest_time, latest_q, latest_a = history_rows[0]
            st.success(f"📌 അവസാനത്തെ ഉത്തരം ({latest_time}) — **{latest_q}**")
            st.markdown(clean_markdown_text(latest_a))

            with st.expander("🗂️ സേവ് ചെയ്ത പഴയ AI ഉത്തരങ്ങൾ (DB History)"):
                for _, dt_s, q_s, a_s in history_rows:
                    st.markdown(f"**{dt_s} — {q_s}**")
                    st.markdown(clean_markdown_text(a_s))
                    st.markdown("---")

    elif app_mode == "⚙️ Settings":
        st.session_state.auto_refresh_enabled = st.toggle(
            "🔄 Auto Refresh (Signals only, 5 min)",
            value=st.session_state.auto_refresh_enabled,
        )
        st.session_state.use_ai_signal_in_advisor = st.toggle(
            "🤖 Use Groq AI inside Signals Advisor (uses quota)",
            value=st.session_state.use_ai_signal_in_advisor,
        )
        st.session_state.aplus_strict = st.toggle("🎯 Enable A+ Strict Filter", value=st.session_state.aplus_strict)
        st.session_state.auto_tg_alerts = st.toggle("📲 Auto Telegram Alerts", value=st.session_state.auto_tg_alerts)
        st.session_state.daily_max_loss = st.number_input("Daily Max Risk (₹)", min_value=500.0, value=float(st.session_state.daily_max_loss), step=250.0)
        st.session_state.daily_target_profit = st.number_input("Daily Profit Target (₹)", min_value=500.0, value=float(st.session_state.daily_target_profit), step=250.0)
        if kill_locked:
            if st.button("🔓 Unlock Kill Switch"):
                set_kill_switch(False)
                st.rerun()
        elif st.button("🛑 Lock Kill Switch"):
            set_kill_switch(True)
            st.rerun()
        if st.button("Logout"):
            st.session_state.auth = False
            st.rerun() 