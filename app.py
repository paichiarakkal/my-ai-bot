import json
import os
import re
import sqlite3
import urllib.parse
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
st.set_page_config(page_title="PAICHI AI TRADING v16.1", layout="wide")
st_autorefresh(interval=60000, key="auto_refresh")

GST = timezone(timedelta(hours=4))
IST = timezone(timedelta(hours=5, minutes=30))
DB_FILE = "paichi_terminal_v16.db"
NIFTY_LOT_SIZE = 75
UPSTOX_BASIC_ORDER_FEE = 20.0  # ₹20 per order (buy + sell ≈ ₹40)

WA_PHONE = st.secrets.get("WA_PHONE", "")
WA_API_KEY = st.secrets.get("WA_API_KEY", "")
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY", "")
TEXT_GROQ_MODEL = "openai/gpt-oss-120b"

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
    conn.commit()
    conn.close()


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


def estimate_basic_net_pnl(gross_pnl: float) -> float:
    brokerage_round_trip = UPSTOX_BASIC_ORDER_FEE * 2  # ₹40
    est_statutory_taxes = abs(gross_pnl) * 0.001
    return gross_pnl - brokerage_round_trip - est_statutory_taxes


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


# --- 3. SESSION & VOLATILITY FILTER ---
def get_market_session_status(now_ist: datetime, atr_val: float, spot_price: float) -> dict:
    t = now_ist.time()
    weekday = now_ist.weekday()
    atr_pct = (atr_val / spot_price * 100) if spot_price > 0 else 0.0

    if weekday >= 5:
        status = "Weekend / Market Closed"
        banner_type = "info"
        msg = "ഇന്ന് വീക്കെൻഡ് (ശനി/ഞായർ) ആയതിനാൽ മാർക്കറ്റ് അവധിയാണ്. അവസാന ഡാറ്റ വെച്ച് പഠനവും പ്രാക്ടീസും നടത്താം."
    elif time(9, 15) <= t <= time(9, 30):
        status = "Opening Volatility (9:15 - 9:30 AM)"
        banner_type = "warning"
        msg = "⚠️ ഓപ്പണിംഗ് വോളാറ്റിലിറ്റി സമയം: ആദ്യ 15 മിനിറ്റിൽ സ്പൈക്കുകൾ വരാം. കാൻഡിൽ ക്ലോസിംഗ് കാത്തിരിക്കുക."
    elif time(9, 30) < t <= time(15, 30):
        status = "Active Market Session"
        banner_type = "success"
        msg = "✅ മാർക്കറ്റ് സെഷൻ സജീവം: ലെവലുകളും Stop-Loss അച്ചടക്കവും കർശനമായി പാലിക്കുക."
    else:
        status = "After-Hours / Post-Market"
        banner_type = "info"
        msg = "🕒 മാർക്കറ്റ് സമയത്തിന് പുറത്താണ്. ഇന്നത്തെ ട്രേഡുകൾ ജേണലിൽ പരിശോധിച്ച് AI Mistake Reviewer ഉപയോഗിക്കാം."

    if atr_pct >= 0.25 and weekday < 5:
        msg += f" | 🔥 High Intraday ATR ({atr_val:.1f} pts / {atr_pct:.2f}%)"

    return {"status": status, "banner_type": banner_type, "message": msg}


# --- 4. PREMIUM FINTECH DESIGN ---
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Poppins:wght@400;600;700;800&display=swap');
    html, body, [class*="css"] { font-family: 'Poppins', sans-serif !important; }
    .stApp { background: linear-gradient(135deg, #120624, #260947, #0B0F19); color: #fff; }
    [data-testid="stSidebar"] { background: rgba(10, 12, 24, 0.92) !important; border-right: 1px solid rgba(255, 215, 0, 0.2); }
    .stButton>button {
        background: linear-gradient(135deg, #FFD700, #FF9900);
        color: #000 !important;
        border-radius: 12px;
        font-weight: 700 !important;
        width: 100%;
        height: 46px;
        font-size: 15px;
        border: none;
        box-shadow: 0 4px 15px rgba(255, 180, 0, 0.35);
    }
    .terminal-banner {
        background: linear-gradient(135deg, rgba(255, 215, 0, 0.14), rgba(138, 43, 226, 0.12));
        padding: 20px;
        border-radius: 18px;
        border: 1px solid rgba(255, 215, 0, 0.3);
        border-left: 8px solid #FFD700;
        margin-bottom: 18px;
        text-align: center;
    }
    .signal-card {
        background: linear-gradient(160deg, rgba(255, 255, 255, 0.08), rgba(255, 255, 255, 0.02));
        backdrop-filter: blur(14px);
        padding: 20px;
        border-radius: 20px;
        border: 2px solid rgba(255, 215, 0, 0.35);
        text-align: center;
        margin-bottom: 16px;
        box-shadow: 0 10px 30px rgba(0, 0, 0, 0.5);
    }
    .level-pill {
        display: inline-block;
        background: rgba(255, 255, 255, 0.08);
        padding: 4px 10px;
        border-radius: 8px;
        font-size: 12px;
        margin: 3px;
        color: #E2E8F0;
    }
    h1, h2, h3, p, label { color: white !important; }
    </style>
""",
    unsafe_allow_html=True,
)

for key, default in [
    ("auth", False),
    ("user", ""),
    ("last_entry_plan", None),
    ("auto_wa_alerts", True),
    ("last_wa_signal_key", ""),
    ("news_list", []),
]:
    if key not in st.session_state:
        st.session_state[key] = default


# --- 5. WHATSAPP & INDICATOR ENGINES ---
def send_callmebot_whatsapp(message_text: str) -> bool:
    if not WA_PHONE or not WA_API_KEY:
        return False
    url = (
        f"https://api.callmebot.com/whatsapp.php?phone={WA_PHONE}"
        f"&text={urllib.parse.quote(message_text)}&apikey={WA_API_KEY}"
    )
    try:
        resp = requests.get(url, timeout=10)
        return resp.status_code == 200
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
        curr_upper = data["Basic_Upper"].iloc[i]
        curr_lower = data["Basic_Lower"].iloc[i]

        if pd.isna(curr_upper) or pd.isna(curr_lower):
            data.iloc[i, data.columns.get_loc("Trend")] = prev_trend
            data.iloc[i, data.columns.get_loc("SuperTrend")] = data["SuperTrend"].iloc[i - 1]
            continue

        curr_upper_f = float(curr_upper)
        curr_lower_f = float(curr_lower)

        if curr_close > prev_upper:
            trend = 1
        elif curr_close < prev_lower:
            trend = -1
        else:
            trend = prev_trend

        final_lower = (
            max(curr_lower_f, prev_lower) if trend == 1 else curr_lower_f
        )
        final_upper = (
            min(curr_upper_f, prev_upper) if trend == -1 else curr_upper_f
        )

        data.iloc[i, data.columns.get_loc("Trend")] = trend
        data.iloc[i, data.columns.get_loc("Final_Lower")] = final_lower
        data.iloc[i, data.columns.get_loc("Final_Upper")] = final_upper
        data.iloc[i, data.columns.get_loc("SuperTrend")] = final_lower if trend == 1 else final_upper

    return data


def calculate_extra_indicators(df: pd.DataFrame) -> dict:
    data = df.copy()
    data["EMA9"] = data["Close"].ewm(span=9, adjust=False).mean()
    data["EMA21"] = data["Close"].ewm(span=21, adjust=False).mean()

    vol = data["Volume"].replace(0, np.nan)
    typical_pv = ((data["High"] + data["Low"] + data["Close"]) / 3) * vol
    cum_vol = vol.cumsum()
    data["VWAP"] = (typical_pv.cumsum() / cum_vol).ffill().fillna(data["Close"])

    data = calculate_supertrend(data)

    sma20 = data["Close"].rolling(window=20).mean()
    std20 = data["Close"].rolling(window=20).std()
    data["BB_Upper"] = sma20 + (2 * std20)
    data["BB_Lower"] = sma20 - (2 * std20)

    high_low = data["High"] - data["Low"]
    high_close = (data["High"] - data["Close"].shift()).abs()
    low_close = (data["Low"] - data["Close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    data["ATR14"] = tr.rolling(window=14).mean()

    latest = data.iloc[-1]
    last_close = float(latest["Close"])
    return {
        "ema9": float(latest["EMA9"]) if pd.notna(latest["EMA9"]) else last_close,
        "ema21": float(latest["EMA21"]) if pd.notna(latest["EMA21"]) else last_close,
        "vwap": float(latest["VWAP"]) if pd.notna(latest["VWAP"]) else last_close,
        "supertrend": float(latest["SuperTrend"]) if pd.notna(latest["SuperTrend"]) else last_close,
        "trend": int(latest["Trend"]) if pd.notna(latest["Trend"]) else 1,
        "bb_upper": float(latest["BB_Upper"]) if pd.notna(latest["BB_Upper"]) else last_close,
        "bb_lower": float(latest["BB_Lower"]) if pd.notna(latest["BB_Lower"]) else last_close,
        "atr": float(latest["ATR14"]) if pd.notna(latest["ATR14"]) else 25.0,
        "df": data,
    }


# --- 6. NEWS FEED ENGINE ---
@st.cache_data(ttl=300)
def get_market_news():
    try:
        url = "https://news.google.com/rss/search?q=Nifty+OR+Sensex+OR+Indian+Stock+Market&hl=en-IN&gl=IN&ceid=IN:en"
        headers = {"User-Agent": "Mozilla/5.0"}
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()

        root = ET.fromstring(response.content)
        news_items = []
        for item in root.findall("./channel/item")[:5]:
            title_el = item.find("title")
            link_el = item.find("link")
            date_el = item.find("pubDate")
            if title_el is None or link_el is None:
                continue
            pub_date_str = ""
            if date_el is not None and date_el.text:
                try:
                    pub_date_str = pd.to_datetime(date_el.text).strftime("%d %b %Y %I:%M %p")
                except Exception:
                    pub_date_str = date_el.text
            news_items.append({"title": title_el.text, "link": link_el.text, "date": pub_date_str})
        return news_items
    except Exception:
        return []


def get_news_sentiment(news_list):
    if not news_list or not GROQ_API_KEY:
        return "Sentiment analysis unavailable."
    titles = "\n".join([f"- {n['title']}" for n in news_list])
    prompt = (
        f"Analyze the sentiment of these recent market news headlines:\n{titles}\n\n"
        "Reply in Malayalam with one short sentence: Is the overall market sentiment Positive, Negative, or Neutral? Why?"
    )
    try:
        client = Groq(api_key=GROQ_API_KEY)
        resp = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=100,
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception:
        return "AI sentiment analysis error."


# --- 7. AI SIGNAL, ENTRY PLAN & MISTAKE REVIEWER ---
def get_ai_trading_signal(asset_name, last_price, rsi, pivot, s1, r1, prev_close, ind):
    if not GROQ_API_KEY:
        return None
    trend_txt = "Bullish (EMA9 > EMA21)" if ind["ema9"] > ind["ema21"] else "Bearish (EMA9 < EMA21)"
    prompt = f"""
    You are an expert Indian Stock Market & Options Analyst. Analyze {asset_name} for educational study only:
    - Current Price: {last_price:.2f}
    - Previous Close: {prev_close:.2f}
    - Pivot: {pivot:.2f} | S1: {s1:.2f} | R1: {r1:.2f}
    - RSI (14): {rsi:.1f} | {trend_txt} | EMA9: {ind['ema9']:.2f} | EMA21: {ind['ema21']:.2f} | ATR14: {ind['atr']:.1f}
    - VWAP: {ind['vwap']:.2f} | SuperTrend: {ind['supertrend']:.2f} (Trend: {'UP' if ind['trend'] == 1 else 'DOWN'})

    Decide signal: "BUY", "SELL", or "WAIT".
    Return ONLY valid JSON:
    {{"signal": "WAIT", "sl": {s1:.2f}, "target": {r1:.2f}, "reason": "Short reason in Malayalam (max 12 words)"}}
    """
    try:
        client = Groq(api_key=GROQ_API_KEY)
        resp = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=160,
            temperature=0.2,
        )
        raw_out = (resp.choices[0].message.content or "").strip()
        json_match = re.search(r"\{.*\}", raw_out, re.DOTALL)
        if json_match:
            return json.loads(json_match.group(0))
    except Exception:
        return None
    return None


def get_ai_entry_plan(asset_name, spot_price, user_sup, user_res, pivot, rsi, ind, trade_dir):
    atr_buf = max(ind["atr"] * 0.75, 10.0)
    if not GROQ_API_KEY:
        if trade_dir == "CE / Bullish Setup" or (
            trade_dir == "Auto (AI Decide)" and spot_price >= pivot and ind["ema9"] >= ind["ema21"]
        ):
            return {
                "model": "Support Bounce / Bullish Continuation",
                "option_bias": "CE",
                "entry": f"{spot_price:.1f}",
                "sl": f"{spot_price - atr_buf:.1f}",
                "target": f"{user_res:.1f}",
                "checklist": "കാൻഡിൽ ക്ലോസിംഗ് കൺഫർമേഷൻ ഇല്ലാതെ എൻട്രി എടുക്കരുത്; 1-ട്രേഡ് നിയമം പാലിക്കുക.",
            }
        if trade_dir == "PE / Bearish Setup" or (
            trade_dir == "Auto (AI Decide)" and spot_price < pivot and ind["ema9"] < ind["ema21"]
        ):
            return {
                "model": "Resistance Rejection / Bearish Breakdown",
                "option_bias": "PE",
                "entry": f"{spot_price:.1f}",
                "sl": f"{spot_price + atr_buf:.1f}",
                "target": f"{user_sup:.1f}",
                "checklist": "റെസിസ്റ്റൻസ് റിജക്ഷൻ ഉറപ്പാക്കിയ ശേഷം മാത്രം പരിഗണിക്കുക; SL കർശനമായി പാലിക്കുക.",
            }
        return {
            "model": "No-Trade / Sideways Range Wait",
            "option_bias": "WAIT",
            "entry": f"{spot_price:.1f}",
            "sl": f"{user_sup - atr_buf:.1f}",
            "target": f"{user_res:.1f}",
            "checklist": "സൈഡ്‌വേസ് റേഞ്ചിൽ തിടുക്കപ്പെട്ട് ട്രേഡ് എടുക്കരുത്; വ്യക്തമായ ബ്രേക്ക്/ബൗൺസ് കാത്തിരിക്കുക.",
        }

    trend_txt = "Bullish (EMA9 > EMA21)" if ind["ema9"] > ind["ema21"] else "Bearish (EMA9 < EMA21)"
    prompt = f"""
    Educational analysis only. Instrument: {asset_name} | Spot: {spot_price:.2f}
    Manual Support: {user_sup:.2f} | Resistance: {user_res:.2f} | Pivot: {pivot:.2f}
    Indicators: {trend_txt}, EMA9={ind['ema9']:.2f}, EMA21={ind['ema21']:.2f}, RSI={rsi:.1f}, ATR14={ind['atr']:.1f}
    View: {trade_dir} | Rule: Max 1 trade per day, strict SL.
    Return ONLY JSON:
    {{"model":"...", "option_bias":"WAIT", "entry":"...", "sl":"...", "target":"...", "checklist":"Malayalam max 15 words"}}
    """
    try:
        client = Groq(api_key=GROQ_API_KEY)
        resp = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=200,
            temperature=0.2,
        )
        raw_out = (resp.choices[0].message.content or "").strip()
        json_match = re.search(r"\{.*\}", raw_out, re.DOTALL)
        if json_match:
            return json.loads(json_match.group(0))
    except Exception:
        pass

    return {
        "model": "AI Fallback - Range Watch",
        "option_bias": "WAIT",
        "entry": f"{spot_price:.1f}",
        "sl": f"{user_sup - ind['atr']:.1f}",
        "target": f"{user_res:.1f}",
        "checklist": "ലെവലുകൾ കൃത്യമായി പരിശോധിച്ച് 1-ട്രേഡ് അച്ചടക്കം പാലിക്കുക.",
    }


def get_ai_mistake_review(trades_df: pd.DataFrame) -> str:
    if trades_df.empty:
        return "ഇതുവരെ ജേണലിൽ ട്രേഡുകളൊന്നുമില്ല."
    if not GROQ_API_KEY:
        wins = int((trades_df["pnl"] > 0).sum())
        return f"* **വിജയിച്ച ട്രേഡുകൾ:** {wins}\n* **നിയമം:** 1-ട്രേഡ് നിയമവും SL-ഉം കർശനമായി പാലിക്കുക."

    sample_rows = trades_df.head(10).to_dict(orient="records")
    prompt = (
        f"Review these virtual study trades in Malayalam (3 concise bullet points): "
        f"{json.dumps(sample_rows, default=str)}"
    )
    try:
        client = Groq(api_key=GROQ_API_KEY)
        resp = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=260,
            temperature=0.3,
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception as e:
        return f"AI റിവ്യൂ എടുക്കാൻ കഴിഞ്ഞില്ല: {e}"


def run_ai_trading_team(asset_name, price, rsi, ind, news_sentiment):
    if not GROQ_API_KEY:
        return {"final_decision": "WAIT", "reason": "API Key Missing.", "analyst": "No API Key", "risk": "No API Key"}
    client = Groq(api_key=GROQ_API_KEY)
    try:
        analyst_view = (
            client.chat.completions.create(
                model=TEXT_GROQ_MODEL,
                messages=[{"role": "user", "content": f"Analyze {asset_name} at {price:.2f}, RSI {rsi:.1f}. 1 sentence in Malayalam."}],
                max_tokens=60,
            )
            .choices[0]
            .message.content.strip()
        )
        risk_view = (
            client.chat.completions.create(
                model=TEXT_GROQ_MODEL,
                messages=[{"role": "user", "content": f"Risk check for {asset_name} RSI {rsi:.1f}. 1 sentence in Malayalam."}],
                max_tokens=60,
            )
            .choices[0]
            .message.content.strip()
        )
        trader_raw = (
            client.chat.completions.create(
                model=TEXT_GROQ_MODEL,
                messages=[
                    {
                        "role": "user",
                        "content": (
                            f"Decide BUY, SELL, or WAIT for {asset_name}. Analyst: {analyst_view}. "
                            f"Risk: {risk_view}. News: {news_sentiment}. Reply ONLY JSON: "
                            f'{{"decision": "WAIT", "reason": "Short Malayalam reason"}}'
                        ),
                    }
                ],
                max_tokens=100,
            )
            .choices[0]
            .message.content
            or ""
        ).strip()
        m = re.search(r"\{.*\}", trader_raw, re.DOTALL)
        parsed = json.loads(m.group(0)) if m else {}
        return {
            "analyst": analyst_view,
            "risk": risk_view,
            "final_decision": parsed.get("decision", "WAIT"),
            "reason": parsed.get("reason", "No reason provided."),
        }
    except Exception as e:
        return {"analyst": "Error", "risk": "Error", "final_decision": "ERROR", "reason": str(e)}


@st.cache_data(ttl=55)
def get_market_advisor(selected_symbols: dict) -> list:
    results = []
    for name, sym in selected_symbols.items():
        try:
            df = yf.Ticker(sym).history(period="5d", interval="5m")
            if df.empty or len(df) < 22:
                continue

            last_p = float(df["Close"].iloc[-1])
            prev_close = float(df["Close"].iloc[-2])

            h = float(df["High"].tail(75).max())
            l = float(df["Low"].tail(75).min())
            pivot = (h + l + prev_close) / 3
            r1 = (2 * pivot) - l
            s1 = (2 * pivot) - h

            delta = df["Close"].diff()
            gain = delta.where(delta > 0, 0.0).rolling(window=14).mean()
            loss = (-delta.where(delta < 0, 0.0)).rolling(window=14).mean()
            last_loss = float(loss.iloc[-1])
            rsi = 100.0 if last_loss == 0 else 100.0 - (100.0 / (1.0 + float(gain.iloc[-1]) / last_loss))

            ind = calculate_extra_indicators(df)
            ai_decision = get_ai_trading_signal(name, last_p, rsi, pivot, s1, r1, prev_close, ind)

            if isinstance(ai_decision, dict):
                signal = str(ai_decision.get("signal", "WAIT")).upper()
                if signal not in ["BUY", "SELL", "WAIT"]:
                    signal = "WAIT"
                reason = str(ai_decision.get("reason", "AI indicator & level check."))
                sl_val = float(ai_decision.get("sl", s1 if signal == "BUY" else r1))
                tgt_val = float(ai_decision.get("target", r1 if signal == "BUY" else s1))
            else:
                reason = "Rule-based EMA, RSI & Pivot check."
                if last_p > pivot and ind["ema9"] > ind["ema21"] and rsi > 55:
                    signal, sl_val, tgt_val = "BUY", s1, r1
                elif last_p < pivot and ind["ema9"] < ind["ema21"] and rsi < 45:
                    signal, sl_val, tgt_val = "SELL", r1, s1
                else:
                    signal, sl_val, tgt_val = "WAIT", s1, r1

            color, icon = ("#00FF88", "🚀") if signal == "BUY" else ("#FF4B4B", "📉") if signal == "SELL" else ("#FFD700", "⚖️")
            chg_pct = ((last_p - prev_close) / prev_close) * 100 if prev_close else 0.0

            results.append(
                {
                    "name": name,
                    "symbol": sym,
                    "price": last_p,
                    "chg_pct": chg_pct,
                    "signal": signal,
                    "reason": reason,
                    "rsi": rsi,
                    "pivot": pivot,
                    "s1": s1,
                    "r1": r1,
                    "sl": sl_val,
                    "target": tgt_val,
                    "color": color,
                    "icon": icon,
                    "indicators": ind,
                    "history": ind["df"].tail(60).reset_index(),
                }
            )
        except Exception:
            continue
    return results


# --- 8. MAIN APP ---
init_db()

if not st.session_state.auth:
    st.markdown('<div style="text-align:center; padding-top:50px;"><h1>🔐 PAICHI AI TRADING TERMINAL v16.1</h1></div>', unsafe_allow_html=True)
    _, col2, _ = st.columns([1, 2, 1])
    with col2:
        u = st.text_input("Username").strip().lower()
        p = st.text_input("Password", type="password")
        if st.button("LOGIN TO TERMINAL"):
            if USERS.get(u) == p:
                st.session_state.auth = True
                st.session_state.user = u
                st.rerun()
            else:
                st.error("Access Denied!")
else:
    curr_user = st.session_state.user
    now_ist = datetime.now(IST)
    now_gst = datetime.now(GST)
    ist_now = now_ist.strftime("%d %b %Y | %I:%M:%S %p IST")
    gst_now = now_gst.strftime("%I:%M %p GST")
    kill_locked = get_kill_switch_status()

    st.markdown(
        f"""
        <div class="terminal-banner">
            <span style="font-size:24px; color:#FFD700; font-weight:800;">🚀 PAICHI AI TRADING TERMINAL v16.1</span><br>
            <span style="font-size:13px; color:#E0B0FF;">Welcome, {curr_user.capitalize()} | 🕒 {ist_now} ({gst_now})</span>
        </div>
    """,
        unsafe_allow_html=True,
    )

    st.sidebar.subheader("📌 Navigation Menu")
    app_mode = st.sidebar.radio(
        "Go to",
        ["📊 Market Signals", "🔍 Search Stock", "🧠 AI Team Planner", "📈 Chart & Levels", "📝 Trading Journal", "⚙️ Settings"],
    )

    st.sidebar.markdown("---")
    st.sidebar.subheader("📰 Live Market News")
    with st.sidebar:
        with st.spinner("Loading News..."):
            news_list = get_market_news()
            st.session_state.news_list = news_list
            if news_list:
                for news in news_list:
                    st.markdown(
                        f"""
                        <div style="background: rgba(255,255,255,0.05); padding: 8px; border-radius: 8px; margin-bottom: 8px; border-left: 3px solid #FFD700;">
                            <a href="{news['link']}" target="_blank" style="color: #00BFFF; text-decoration: none; font-size: 13px; font-weight: 600;">{news['title']}</a><br>
                            <span style="color: #aaa; font-size: 10px;">{news['date']}</span>
                        </div>
                    """,
                        unsafe_allow_html=True,
                    )
            else:
                st.info("No news available right now.")

    if app_mode == "🔍 Search Stock":
        st.sidebar.markdown("---")
        search_ticker = st.sidebar.text_input("Enter Ticker (e.g., RELIANCE.NS)", value="RELIANCE.NS").strip().upper()
        symbols_map = {search_ticker: search_ticker} if search_ticker else {"Nifty 50": "^NSEI"}
    else:
        symbols_map = {"Nifty 50": "^NSEI"}

    with st.spinner("Fetching Live Market Data..."):
        markets = get_market_advisor(symbols_map)

    if not markets:
        st.warning("No data found for this ticker.")
        st.stop()

    chosen = markets[0]
    chosen_ind = chosen["indicators"]
    hist_df = chosen["history"]
    time_col = "Datetime" if "Datetime" in hist_df.columns else hist_df.columns[0]

    if kill_locked:
        st.error("🛑 Kill Switch ACTIVE: ഇന്നത്തേക്ക് ട്രേഡിംഗ് ലോക്ക് ചെയ്തിരിക്കുന്നു (One-Day One Trade discipline).")

    sess_info = get_market_session_status(now_ist, chosen_ind["atr"], chosen["price"])
    getattr(st, sess_info["banner_type"])(sess_info["message"])

    if app_mode == "📊 Market Signals":
        st.subheader("📊 Live AI Market Signals")
        ind = chosen["indicators"]
        st.markdown(
            f"""
            <div class="signal-card" style="border-color: {chosen['color']} !important;">
                <h3 style="color:#E0B0FF !important; margin-bottom:4px;">{chosen["name"]}</h3>
                <div style="color:{chosen["color"]} !important; font-size:42px; font-weight:800; line-height:1.1;">{chosen["icon"]} {chosen["signal"]}</div>
                <div style="color:#FFD700 !important; font-size:32px; font-weight:700; margin:6px 0;">{chosen["price"]:,.2f} <span style="font-size:15px;">({chosen["chg_pct"]:+.2f}%)</span></div>
                <div>
                    <span class="level-pill">S1: {chosen["s1"]:,.1f}</span>
                    <span class="level-pill">Pivot: {chosen["pivot"]:,.1f}</span>
                    <span class="level-pill">R1: {chosen["r1"]:,.1f}</span>
                </div>
                <div style="margin-top:6px;">
                    <span class="level-pill">EMA9: {ind["ema9"]:,.1f}</span>
                    <span class="level-pill">EMA21: {ind["ema21"]:,.1f}</span>
                    <span class="level-pill">ATR14: {ind["atr"]:,.1f}</span>
                    <span class="level-pill">RSI: {chosen["rsi"]:.1f}</span>
                </div>
                <div style="margin-top:6px;">
                    <span class="level-pill">VWAP: {ind['vwap']:,.1f}</span>
                    <span class="level-pill" style="color: {'#00FF88' if ind['trend'] == 1 else '#FF4B4B'};">ST: {ind['supertrend']:,.1f}</span>
                </div>
                <div style="margin-top:6px;">
                    <span class="level-pill" style="color:#FF8080;">🛑 SL: {chosen["sl"]:,.1f}</span>
                    <span class="level-pill" style="color:#80FFAA;">🎯 Target: {chosen["target"]:,.1f}</span>
                </div>
                <p style="color:#FFD700; font-size:13px; font-style:italic; margin-top:10px;">🧠 {chosen["reason"]}</p>
            </div>
        """,
            unsafe_allow_html=True,
        )

        active_news = st.session_state.news_list
        if active_news:
            st.info(f"🧠 **AI News Sentiment:** {get_news_sentiment(active_news)}")

        sig_key = f"{now_ist.strftime('%Y-%m-%d')}_{chosen['name']}_{chosen['signal']}"
        if st.session_state.auto_wa_alerts and chosen["signal"] in ["BUY", "SELL"] and st.session_state.last_wa_signal_key != sig_key:
            auto_msg = f"🚀 *PAICHI SIGNAL*\nAsset: {chosen['name']}\nSignal: {chosen['signal']}\nPrice: {chosen['price']:.2f}"
            if send_callmebot_whatsapp(auto_msg):
                st.session_state.last_wa_signal_key = sig_key
                st.toast("Auto WhatsApp alert sent!")

        if st.button("📲 Send WhatsApp Alert"):
            msg = f"🚀 *PAICHI SIGNAL*\nAsset: {chosen['name']}\nSignal: {chosen['signal']}\nPrice: {chosen['price']:.2f}"
            if send_callmebot_whatsapp(msg):
                st.success("Alert Sent!")
            else:
                st.warning("WhatsApp secrets configure ചെയ്യുക (WA_PHONE, WA_API_KEY).")

    elif app_mode == "🧠 AI Team Planner":
        st.subheader("🤖 AI Setup & Entry Agent")
        m_col1, m_col2, m_col3 = st.columns(3)
        with m_col1:
            user_sup = st.number_input("Your Chart Support Level", value=round(chosen["s1"], 1), step=5.0)
        with m_col2:
            user_res = st.number_input("Your Chart Resistance Level", value=round(chosen["r1"], 1), step=5.0)
        with m_col3:
            trade_dir = st.selectbox("Preferred Study View", ["Auto (AI Decide)", "CE / Bullish Setup", "PE / Bearish Setup"])

        if st.button("🧠 Generate AI Plan"):
            with st.spinner("Analyzing..."):
                st.session_state.last_entry_plan = get_ai_entry_plan(
                    chosen["name"], chosen["price"], float(user_sup), float(user_res),
                    chosen["pivot"], chosen["rsi"], chosen_ind, trade_dir,
                )

        if st.session_state.last_entry_plan:
            plan = st.session_state.last_entry_plan
            st.markdown(
                f"""
                <div class="signal-card" style="text-align:left;">
                    <h3 style="color:#FFD700 !important;">🧠 AI Plan</h3>
                    <p><b>Setup Model:</b> {plan.get('model', '-')} | <b>Option Bias:</b> {plan.get('option_bias', '-')}</p>
                    <p><b>Entry Zone:</b> <code>{plan.get('entry', '-')}</code></p>
                    <p><b>Stop-Loss (SL):</b> <code>{plan.get('sl', '-')}</code> | <b>Target:</b> <code>{plan.get('target', '-')}</code></p>
                    <p style="color:#E0B0FF;"><b>Checklist:</b> {plan.get('checklist', '-')}</p>
                </div>
            """,
                unsafe_allow_html=True,
            )

        st.markdown("---")
        st.subheader("👥 Multi-Agent Trading Team Analysis")
        if st.button("🚀 Run AI Trading Team"):
            with st.spinner("AI ടീം വിശകലനം ചെയ്യുന്നു..."):
                sentiment = get_news_sentiment(st.session_state.news_list) if st.session_state.news_list else "Neutral"
                team_result = run_ai_trading_team(chosen["name"], chosen["price"], chosen["rsi"], chosen_ind, sentiment)
                st.markdown(
                    f"""
                    <div class="signal-card" style="text-align:left; border-color: #FFD700 !important;">
                        <h3 style="color:#FFD700 !important;">🧠 Final Team Decision: {team_result['final_decision']}</h3>
                        <p><b>📊 Analyst View:</b> {team_result['analyst']}</p>
                        <p><b>🛡️ Risk Manager View:</b> {team_result['risk']}</p>
                        <p><b>📰 News Sentiment:</b> {sentiment}</p>
                        <p style="color:#E0B0FF;"><b>💡 Final Reason:</b> {team_result['reason']}</p>
                    </div>
                """,
                    unsafe_allow_html=True,
                )

    elif app_mode == "📈 Chart & Levels":
        st.subheader(f"{chosen['name']} Chart & Levels")
        fig = go.Figure(
            data=[
                go.Candlestick(
                    x=hist_df[time_col], open=hist_df["Open"], high=hist_df["High"],
                    low=hist_df["Low"], close=hist_df["Close"], name=chosen["name"],
                )
            ]
        )
        for col_name, label, color, dash in [
            ("EMA9", "EMA 9", "#00BFFF", "solid"),
            ("EMA21", "EMA 21", "#FFA500", "solid"),
            ("VWAP", "VWAP", "#FF00FF", "dot"),
            ("SuperTrend", "SuperTrend", "#FFD700", "solid"),
        ]:
            if col_name in hist_df.columns:
                fig.add_trace(go.Scatter(x=hist_df[time_col], y=hist_df[col_name], mode="lines", name=label, line=dict(color=color, width=1.4, dash=dash)))

        fig.add_hline(y=chosen["r1"], line_dash="dash", line_color="#00FF88", annotation_text="R1 Resistance")
        fig.add_hline(y=chosen["s1"], line_dash="dash", line_color="#FF4B4B", annotation_text="S1 Support")
        fig.add_hline(y=chosen["pivot"], line_dash="dot", line_color="#FFD700", annotation_text="Pivot")
        fig.update_layout(xaxis_rangeslider_visible=False, template="plotly_dark", height=500, margin=dict(l=10, r=10, t=40, b=10))
        st.plotly_chart(fig, use_container_width=True)

    elif app_mode == "📝 Trading Journal":
        st.subheader("✅ Pre-Trade Checklist & Journal")
        j_df = get_journal_df()
        today_str = now_ist.strftime("%Y-%m-%d")
        today_count = int((j_df["trade_date"] == today_str).sum()) if not j_df.empty else 0
        st.caption(f"ഇന്നത്തെ ട്രേഡുകൾ: {today_count} / 1 (One-Day One Trade rule)")

        c1, c2, c3, c4 = st.columns(4)
        checklist_ok = all([
            c1.checkbox("S/R marked"),
            c2.checkbox("SL set"),
            c3.checkbox("1-trade rule"),
            c4.checkbox("No FOMO"),
        ])

        with st.form("journal_entry_form"):
            j_model = st.text_input("Setup Model", value="Study Setup")
            j_bias = st.selectbox("Option Bias", ["CE", "PE"])
            j_entry = st.number_input("Entry Level", min_value=0.01, value=float(chosen["price"]), step=5.0)
            j_qty = st.number_input("Quantity", min_value=1, value=NIFTY_LOT_SIZE, step=1)
            if st.form_submit_button("💾 Log Trade"):
                if kill_locked:
                    st.error("Kill Switch സജീവമാണ് — പുതിയ ട്രേഡ് ലോഗ് ചെയ്യാനാവില്ല.")
                elif not checklist_ok:
                    st.warning("4 ചെക്ക്‌ലിസ്റ്റ് പോയിന്റുകളും പൂർത്തിയാക്കുക.")
                else:
                    add_journal_trade(curr_user, chosen["name"], j_model, j_bias, float(j_entry), 0.0, 0.0, int(j_qty), "YES", "")
                    st.success("Logged!")
                    st.rerun()

        if not j_df.empty:
            open_trades = j_df[j_df["status"] == "OPEN"]
            if not open_trades.empty:
                with st.form("close_trade_form"):
                    sel_id = st.selectbox("Close OPEN Trade ID", open_trades["id"].tolist())
                    exit_p = st.number_input("Exit Price", min_value=0.01, value=float(chosen["price"]), step=1.0)
                    if st.form_submit_button("✅ Close Trade & Calculate P&L"):
                        gross = close_journal_trade(int(sel_id), float(exit_p))
                        net = estimate_basic_net_pnl(gross)
                        st.success(f"Closed! Gross P&L: ₹{gross:,.2f} | Est. Basic Net P&L: ₹{net:,.2f}")
                        st.rerun()
            st.dataframe(j_df, use_container_width=True)

        if st.button("🔍 Generate AI Review"):
            with st.spinner("Reviewing..."):
                st.markdown(get_ai_mistake_review(j_df))

    elif app_mode == "⚙️ Settings":
        st.subheader("⚙️ Terminal Controls")
        st.session_state.auto_wa_alerts = st.toggle("📲 Enable Auto WhatsApp Signal Alerts", value=st.session_state.auto_wa_alerts)

        if kill_locked:
            st.error("🛑 Kill Switch ACTIVE")
            if st.button("🔓 Unlock"):
                set_kill_switch(False)
                st.rerun()
        else:
            if st.button("🛑 Activate Kill Switch"):
                set_kill_switch(True)
                st.rerun()

        if st.button("🔄 Refresh Market Data"):
            st.cache_data.clear()
            st.rerun()

        if st.button("Logout"):
            st.session_state.auth = False
            st.rerun()