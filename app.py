import json
import math
import os
import random
import re
import sqlite3
import urllib.parse
from datetime import datetime, time, timedelta, timezone

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
import yfinance as yf
from groq import Groq
from streamlit_autorefresh import st_autorefresh

# --- 1. CONFIG & SETTINGS ---
st.set_page_config(page_title="PAICHI AI TRADING v13.2", layout="wide")
st_autorefresh(interval=60000, key="auto_refresh")

GST = timezone(timedelta(hours=4))
IST = timezone(timedelta(hours=5, minutes=30))
DB_FILE = "paichi_terminal_v13.db"
NIFTY_LOT_SIZE = 75

WA_PHONE = st.secrets.get("WA_PHONE", "971551347989")
WA_API_KEY = st.secrets.get("WA_API_KEY", "7463030")
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY", "")
TEXT_GROQ_MODEL = "openai/gpt-oss-120b"

USERS = st.secrets.get("TERMINAL_USERS", {
    "faisal": "faisal147",
    "shabana": "shabana123",
    "admin": "paichi786",
})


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


def add_journal_trade(user_name, asset, setup_model, option_bias, entry_price, sl_price, target_price, qty, followed_rules, notes):
    today_ist = datetime.now(IST).strftime("%Y-%m-%d")
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO journal_trades (
            trade_date, user_name, asset, setup_model, option_bias,
            entry_price, sl_price, target_price, qty, followed_rules, status, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
    """, (today_ist, user_name, asset, setup_model, option_bias, entry_price, sl_price, target_price, qty, followed_rules, notes))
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
    cur.execute("""
        UPDATE journal_trades
        SET exit_price = ?, pnl = ?, status = 'CLOSED'
        WHERE id = ?
    """, (exit_price, pnl, trade_id))
    conn.commit()
    conn.close()
    return pnl


def get_journal_df() -> pd.DataFrame:
    conn = sqlite3.connect(DB_FILE)
    df = pd.read_sql_query("SELECT * FROM journal_trades ORDER BY id DESC", conn)
    conn.close()
    return df


def get_stored_signal(asset_name: str) -> str:
    filename = f"sig_{asset_name.replace(' ', '_')}.txt"
    if os.path.exists(filename):
        with open(filename, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def save_signal_to_file(asset_name: str, signal_text: str):
    filename = f"sig_{asset_name.replace(' ', '_')}.txt"
    with open(filename, "w", encoding="utf-8") as f:
        f.write(signal_text)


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


# --- 3. OPTION STRIKE PICKER HELPER (ATM / ITM / OTM) ---
def compute_option_strikes(spot_price: float, step: int = 50) -> dict:
    atm = int(round(spot_price / step) * step)
    return {
        "atm": atm,
        "itm_ce": atm - step,
        "otm_ce": atm + step,
        "itm_pe": atm + step,
        "otm_pe": atm - step,
    }


# --- 4. SESSION & VOLATILITY FILTER ---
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


# --- 5. PREMIUM FINTECH DESIGN ---
st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Poppins:wght@400;600;700;800&display=swap');
    html, body, [class*="css"] { font-family: 'Poppins', sans-serif !important; }
    .stApp { background: linear-gradient(135deg, #120624, #260947, #0B0F19); color: #fff; }
    [data-testid="stSidebar"] { background: rgba(10, 12, 24, 0.94) !important; border-right: 1px solid rgba(255, 215, 0, 0.25); }
    .stButton>button {
        background: linear-gradient(135deg, #FFD700, #FF9900);
        color: #000 !important;
        border-radius: 12px;
        font-weight: 700 !important;
        width: 100%;
        height: 44px;
        font-size: 14px;
        border: none;
        box-shadow: 0 4px 15px rgba(255, 180, 0, 0.3);
    }
    .terminal-banner {
        background: linear-gradient(135deg, rgba(255, 215, 0, 0.14), rgba(138, 43, 226, 0.12));
        padding: 18px;
        border-radius: 18px;
        border: 1px solid rgba(255, 215, 0, 0.3);
        border-left: 8px solid #FFD700;
        margin-bottom: 16px;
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
""", unsafe_allow_html=True)

if "auth" not in st.session_state:
    st.session_state.auth = False
if "user" not in st.session_state:
    st.session_state.user = ""
if "last_entry_plan" not in st.session_state:
    st.session_state.last_entry_plan = None
if "selected_strike_label" not in st.session_state:
    st.session_state.selected_strike_label = None
if "selected_strike_bias" not in st.session_state:
    st.session_state.selected_strike_bias = "CE"


# --- 6. WHATSAPP & INDICATOR ENGINES ---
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


def calculate_extra_indicators(df: pd.DataFrame) -> dict:
    data = df.copy()
    data["EMA9"] = data["Close"].ewm(span=9, adjust=False).mean()
    data["EMA21"] = data["Close"].ewm(span=21, adjust=False).mean()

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
        "bb_upper": float(latest["BB_Upper"]) if pd.notna(latest["BB_Upper"]) else last_close,
        "bb_lower": float(latest["BB_Lower"]) if pd.notna(latest["BB_Lower"]) else last_close,
        "atr": float(latest["ATR14"]) if pd.notna(latest["ATR14"]) else 25.0,
        "df": data,
    }


def extract_first_number(text_val, fallback: float) -> float:
    if isinstance(text_val, (int, float)):
        return float(text_val)
    match = re.search(r"\d+(?:\.\d+)?", str(text_val).replace(",", ""))
    return float(match.group(0)) if match else float(fallback)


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

    Decide signal: "BUY", "SELL", or "WAIT" (choose WAIT if sideways or unclear).
    Suggest realistic Stop-Loss (sl) and Target (target).
    Return ONLY valid JSON (no markdown):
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
    except Exception as e:
        print(f"AI Signal Error: {e}")
    return None


def get_ai_entry_plan(
    asset_name: str,
    spot_price: float,
    user_sup: float,
    user_res: float,
    pivot: float,
    rsi: float,
    ind: dict,
    trade_dir: str,
) -> dict:
    trend_txt = "Bullish (EMA9 > EMA21)" if ind["ema9"] > ind["ema21"] else "Bearish (EMA9 < EMA21)"

    if not GROQ_API_KEY:
        atr_buf = max(ind["atr"] * 0.75, 10.0)
        if trade_dir == "CE / Bullish Setup" or (trade_dir == "Auto (AI Decide)" and spot_price >= pivot and ind["ema9"] >= ind["ema21"]):
            return {
                "model": "Support Bounce / Bullish Continuation",
                "option_bias": "CE",
                "entry": f"{spot_price:.1f}",
                "sl": f"{spot_price - atr_buf:.1f}",
                "target": f"{user_res:.1f}",
                "checklist": "കാൻഡിൽ ക്ലോസിംഗ് കൺഫർമേഷൻ ഇല്ലാതെ എൻട്രി എടുക്കരുത്; 1-ട്രേഡ് നിയമം പാലിക്കുക.",
            }
        if trade_dir == "PE / Bearish Setup" or (trade_dir == "Auto (AI Decide)" and spot_price < pivot and ind["ema9"] < ind["ema21"]):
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

    prompt = f"""
    You are a disciplined Nifty Options study coach (educational analysis only, NOT financial advice).
    Analyze this setup:
    - Instrument: {asset_name} | Spot Price: {spot_price:.2f}
    - Manual Support: {user_sup:.2f} | Manual Resistance: {user_res:.2f} | Pivot: {pivot:.2f}
    - Indicators: {trend_txt}, EMA9={ind['ema9']:.2f}, EMA21={ind['ema21']:.2f}, RSI={rsi:.1f}, ATR14={ind['atr']:.1f}
    - Bollinger Range: {ind['bb_lower']:.2f} to {ind['bb_upper']:.2f}
    - Trader View: {trade_dir} | Rule: Max 1 trade per day, strict Stop-Loss.

    Suggest:
    1) Setup model name
    2) Option bias ("CE", "PE", or "WAIT")
    3) Entry level/zone
    4) Stop-Loss level & Target level
    5) Short Malayalam study checklist (max 15 words)

    Return ONLY valid JSON (no markdown):
    {{"model":"...", "option_bias":"WAIT", "entry":"...", "sl":"...", "target":"...", "checklist":"..."}}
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
    except Exception as e:
        print(f"AI Entry Plan Error: {e}")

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
        return "ഇതുവരെ ജേണലിൽ ട്രേഡുകളൊന്നുമില്ല. കുറച്ച് വെർച്വൽ ട്രേഡുകൾ രേഖപ്പെടുത്തിയ ശേഷം AI റിവ്യൂ നോക്കാം."

    sample_rows = trades_df.head(10)[
        ["trade_date", "asset", "setup_model", "option_bias", "entry_price", "sl_price", "target_price", "exit_price", "pnl", "followed_rules", "status", "notes"]
    ].to_dict(orient="records")

    if not GROQ_API_KEY:
        wins = int((trades_df["pnl"] > 0).sum())
        rule_yes = int((trades_df["followed_rules"] == "YES").sum())
        return (
            f"* **നല്ല കാര്യം:** {rule_yes} ട്രേഡുകളിൽ നിയമങ്ങൾ പാലിച്ചു; വിജയിച്ച ട്രേഡുകൾ: {wins}.\n"
            f"* **ശ്രദ്ധിക്കേണ്ടത്:** ഓരോ ട്രേഡിനും കൃത്യമായ Stop-Loss നിശ്ചയിച്ച് 1-ട്രേഡ് നിയമം തുടരുക."
        )

    prompt = f"""
    You are a strict, supportive trading coach reviewing virtual study trades in Malayalam.
    Recent trades data: {json.dumps(sample_rows, default=str)}

    Write a concise review in simple Malayalam with 3 bullet points:
    1) What went well / discipline strength
    2) Main mistake or risk to improve
    3) One concrete rule for the next session
    Keep it practical and under 120 words.
    """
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


# --- 8. OPTION CHAIN ANALYSIS ---
@st.cache_data(ttl=60)
def get_option_chain_data(symbol="NIFTY", spot_price=20000):
    try:
        url = f"https://www.nseindia.com/api/option-chain-indices?symbol={symbol}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
        }
        session = requests.Session()
        session.get("https://www.nseindia.com", headers=headers)
        response = session.get(url, headers=headers, timeout=5)
        if response.status_code == 200:
            data = response.json()
            records = data.get("records", {}).get("data", [])
            filtered = [r for r in records if abs(r["strikePrice"] - spot_price) < 500]
            if filtered:
                return filtered, "LIVE"
    except Exception:
        pass

    strikes = [int(round(spot_price / 50) * 50) + i * 50 for i in range(-4, 5)]
    demo_data = []
    for strike in strikes:
        call_oi = max(1000, int(50000 - abs(strike - spot_price) * 100)) + random.randint(-500, 500)
        put_oi = max(1000, int(50000 - abs(strike - spot_price) * 100)) + random.randint(-500, 500)
        demo_data.append({
            "strikePrice": strike,
            "CE": {"openInterest": call_oi, "changeinOpenInterest": random.randint(-5000, 5000)},
            "PE": {"openInterest": put_oi, "changeinOpenInterest": random.randint(-5000, 5000)},
        })
    return demo_data, "SIMULATED"


def display_option_chain(spot_price, symbol="NIFTY"):
    st.markdown("### ⛓️ Option Chain Analysis")
    with st.spinner("Loading Option Chain Data..."):
        option_data, source = get_option_chain_data(symbol, spot_price)

    if source == "SIMULATED":
        st.caption("⚠️ NSE ഡാറ്റ ലഭ്യമല്ല. ഇത് സിമുലേറ്റ് ചെയ്ത ഡാറ്റയാണ് (പഠന ആവശ്യത്തിന് മാത്രം).")

    chain_rows = [{
        "Strike": r["strikePrice"],
        "Call OI": r["CE"]["openInterest"],
        "Call Chg": r["CE"].get("changeinOpenInterest", 0),
        "Put OI": r["PE"]["openInterest"],
        "Put Chg": r["PE"].get("changeinOpenInterest", 0),
    } for r in option_data]

    df_chain = pd.DataFrame(chain_rows).sort_values("Strike")
    max_call_oi = df_chain.loc[df_chain["Call OI"].idxmax()]
    max_put_oi = df_chain.loc[df_chain["Put OI"].idxmax()]

    c1, c2 = st.columns(2)
    c1.metric("🔴 Major Resistance (Max Call OI)", f"{int(max_call_oi['Strike'])}", f"{int(max_call_oi['Call OI']):,} OI")
    c2.metric("🟢 Major Support (Max Put OI)", f"{int(max_put_oi['Strike'])}", f"{int(max_put_oi['Put OI']):,} OI")

    fig = go.Figure()
    fig.add_trace(go.Bar(x=df_chain["Strike"].astype(str), y=df_chain["Call OI"], name="Call OI", marker_color="#FF4B4B"))
    fig.add_trace(go.Bar(x=df_chain["Strike"].astype(str), y=df_chain["Put OI"], name="Put OI", marker_color="#00FF88"))
    fig.update_layout(
        title="Open Interest (OI) Distribution",
        barmode="group",
        template="plotly_dark",
        height=300,
        margin=dict(l=10, r=10, t=40, b=10),
    )
    st.plotly_chart(fig, use_container_width=True)


# --- 9. MARKET ADVISOR ENGINE ---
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
            if last_loss == 0:
                rsi = 100.0
            else:
                rs = float(gain.iloc[-1]) / last_loss
                rsi = 100.0 - (100.0 / (1.0 + rs))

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

            if signal == "BUY":
                color, icon = "#00FF88", "🚀"
            elif signal == "SELL":
                color, icon = "#FF4B4B", "📉"
            else:
                color, icon = "#FFD700", "⚖️"

            chg_pct = ((last_p - prev_close) / prev_close) * 100 if prev_close else 0.0

            results.append({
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
            })
        except Exception as e:
            print(f"Data Error ({name}): {e}")
    return results


# --- 10. MAIN APP ---
init_db()

if not st.session_state.auth:
    st.markdown('<div style="text-align:center; padding-top:50px;"><h1>🔐 PAICHI AI TRADING TERMINAL v13.2</h1></div>', unsafe_allow_html=True)
    col1, col2, col3 = st.columns([1, 2, 1])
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

    # --- SIDEBAR MENU & CONTROLS ---
    st.sidebar.markdown(f"### 👤 {curr_user.capitalize()}")
    nav_page = st.sidebar.radio(
        "🧭 Navigation",
        [
            "📊 Live Signals & Chart",
            "🤖 AI Entry Agent",
            "🧮 Risk & Option Calc",
            "📓 Journal & AI Review",
        ],
    )

    st.sidebar.markdown("---")
    st.sidebar.subheader("⚙️ Terminal Controls")
    focus_nifty_only = st.sidebar.toggle("🎯 Nifty 50 Focus Mode Only", value=True)
    auto_wa_alerts = st.sidebar.toggle("📲 WhatsApp Signal Alerts", value=True)

    kill_locked = get_kill_switch_status()
    if kill_locked:
        st.sidebar.error("🛑 1-Trade Kill Switch: ACTIVE")
        if st.sidebar.button("🔓 Unlock Kill Switch"):
            set_kill_switch(False)
            st.rerun()
    else:
        if st.sidebar.button("🛑 Activate 1-Trade Kill Switch"):
            set_kill_switch(True)
            st.rerun()

    if st.sidebar.button("🔄 Refresh Market Data"):
        st.cache_data.clear()
        st.rerun()

    if st.sidebar.button("🚪 Logout"):
        st.session_state.auth = False
        st.rerun()

    # --- TOP BANNER & SESSION STATUS ---
    st.markdown(f"""
        <div class="terminal-banner">
            <span style="font-size:24px; color:#FFD700; font-weight:800;">🚀 PAICHI AI TRADING TERMINAL v13.2</span><br>
            <span style="font-size:13px; color:#E0B0FF;">{nav_page} | 🕒 {ist_now} ({gst_now})</span>
        </div>
    """, unsafe_allow_html=True)

    symbols_map = {"Nifty 50": "^NSEI"} if focus_nifty_only else {
        "Nifty 50": "^NSEI",
        "Bank Nifty": "^NSEBANK",
        "India VIX": "^INDIAVIX",
    }

    markets = get_market_advisor(symbols_map)

    if markets:
        lead_m = markets[0]
        sess_info = get_market_session_status(now_ist, lead_m["indicators"]["atr"], lead_m["price"])
        if sess_info["banner_type"] == "warning":
            st.warning(sess_info["message"])
        elif sess_info["banner_type"] == "success":
            st.success(sess_info["message"])
        else:
            st.info(sess_info["message"])

    # --- AUTOMATIC ALERT CHECKER ---
    if markets and auto_wa_alerts and not kill_locked:
        for m in markets:
            asset_name = m["name"]
            current_signal = m["signal"]
            prev_signal = get_stored_signal(asset_name)

            if prev_signal != current_signal and current_signal in ["BUY", "SELL"]:
                auto_msg = (
                    f"{m['icon']} *PAICHI AI SIGNAL* {m['icon']}\n\n"
                    f"📦 *Asset:* {asset_name}\n"
                    f"🚦 *Signal:* {current_signal}\n"
                    f"💰 *Price:* {m['price']:,.2f}\n"
                    f"🎯 *Target:* {m['target']:,.2f} | 🛑 *SL:* {m['sl']:,.2f}\n"
                    f"📊 *RSI:* {m['rsi']:.1f} | *EMA9:* {m['indicators']['ema9']:.1f}\n"
                    f"🧠 *AI Note:* {m['reason']}\n"
                    f"⏰ *Time:* {ist_now}"
                )
                send_callmebot_whatsapp(auto_msg)
                save_signal_to_file(asset_name, current_signal)

    if not markets:
        st.warning("Fetching Live Market Data... മാർക്കറ്റ് അവധി ദിവസമാണെങ്കിൽ അവസാന ക്ലോസിങ് ഡാറ്റ ലോഡ് ആകുന്നതാണ്.")
    else:
        selected_chart_asset = st.selectbox("📈 Select Instrument", [m["name"] for m in markets])
        chosen = next((m for m in markets if m["name"] == selected_chart_asset), markets[0])
        chosen_ind = chosen["indicators"]
        hist_df = chosen["history"]
        time_col = "Datetime" if "Datetime" in hist_df.columns else hist_df.columns[0]

        strike_step = 100 if "BANK" in chosen["name"].upper() else 50
        strikes_info = compute_option_strikes(chosen["price"], step=strike_step)

        # =========================================================
        # PAGE 1: LIVE SIGNALS & CHART
        # =========================================================
        if nav_page == "📊 Live Signals & Chart":
            st.subheader("📊 Live AI Market Signals & Indicators (Study Only)")
            cols = st.columns(len(markets))
            for i, m in enumerate(markets):
                ind = m["indicators"]
                with cols[i]:
                    st.markdown(f"""
                        <div class="signal-card" style="border-color: {m['color']} !important;">
                            <h3 style="color:#E0B0FF !important; margin-bottom:4px;">{m["name"]}</h3>
                            <div style="color:{m["color"]} !important; font-size:42px; font-weight:800; line-height:1.1;">{m["icon"]} {m["signal"]}</div>
                            <div style="color:#FFD700 !important; font-size:32px; font-weight:700; margin:6px 0;">{m["price"]:,.2f} <span style="font-size:15px;">({m["chg_pct"]:+.2f}%)</span></div>
                            <div>
                                <span class="level-pill">S1: {m["s1"]:,.1f}</span>
                                <span class="level-pill">Pivot: {m["pivot"]:,.1f}</span>
                                <span class="level-pill">R1: {m["r1"]:,.1f}</span>
                            </div>
                            <div style="margin-top:6px;">
                                <span class="level-pill">EMA9: {ind["ema9"]:,.1f}</span>
                                <span class="level-pill">EMA21: {ind["ema21"]:,.1f}</span>
                                <span class="level-pill">ATR14: {ind["atr"]:,.1f}</span>
                                <span class="level-pill">RSI: {m["rsi"]:.1f}</span>
                            </div>
                            <div style="margin-top:6px;">
                                <span class="level-pill" style="color:#FF8080;">🛑 SL: {m["sl"]:,.1f}</span>
                                <span class="level-pill" style="color:#80FFAA;">🎯 Target: {m["target"]:,.1f}</span>
                            </div>
                            <p style="color:#FFD700; font-size:13px; font-style:italic; margin-top:10px;">🧠 {m["reason"]}</p>
                        </div>
                    """, unsafe_allow_html=True)

            fig = go.Figure(data=[
                go.Candlestick(
                    x=hist_df[time_col],
                    open=hist_df["Open"],
                    high=hist_df["High"],
                    low=hist_df["Low"],
                    close=hist_df["Close"],
                    name=chosen["name"],
                )
            ])
            if "EMA9" in hist_df.columns:
                fig.add_trace(go.Scatter(x=hist_df[time_col], y=hist_df["EMA9"], mode="lines", name="EMA 9", line=dict(color="#00BFFF", width=1.8)))
            if "EMA21" in hist_df.columns:
                fig.add_trace(go.Scatter(x=hist_df[time_col], y=hist_df["EMA21"], mode="lines", name="EMA 21", line=dict(color="#FFA500", width=1.8)))

            fig.add_hline(y=chosen["r1"], line_dash="dash", line_color="#00FF88", annotation_text="R1")
            fig.add_hline(y=chosen["s1"], line_dash="dash", line_color="#FF4B4B", annotation_text="S1")
            fig.add_hline(y=chosen["pivot"], line_dash="dot", line_color="#FFD700", annotation_text="Pivot")

            fig.update_layout(
                title=f"{chosen['name']} 5-Min Chart (EMA 9/21 + Pivot/S1/R1)",
                xaxis_rangeslider_visible=False,
                template="plotly_dark",
                height=420,
                margin=dict(l=10, r=10, t=40, b=10),
            )
            st.plotly_chart(fig, use_container_width=True)

            if chosen["name"] == "Nifty 50":
                display_option_chain(chosen["price"], symbol="NIFTY")
            elif chosen["name"] == "Bank Nifty":
                display_option_chain(chosen["price"], symbol="BANKNIFTY")

        # =========================================================
        # PAGE 2: AI ENTRY AGENT
        # =========================================================
        elif nav_page == "🤖 AI Entry Agent":
            st.subheader("🤖 AI Setup & Entry Agent (Manual Levels + Indicators)")
            m_col1, m_col2, m_col3 = st.columns(3)
            with m_col1:
                user_sup = st.number_input("Your Chart Support Level", value=round(chosen["s1"], 1), step=5.0)
            with m_col2:
                user_res = st.number_input("Your Chart Resistance Level", value=round(chosen["r1"], 1), step=5.0)
            with m_col3:
                trade_dir = st.selectbox("Preferred Study View", ["Auto (AI Decide)", "CE / Bullish Setup", "PE / Bearish Setup"])

            if st.button("🧠 Generate AI Entry & Model Plan"):
                with st.spinner("Analyzing indicators, support/resistance & setup model..."):
                    st.session_state.last_entry_plan = get_ai_entry_plan(
                        asset_name=chosen["name"],
                        spot_price=chosen["price"],
                        user_sup=float(user_sup),
                        user_res=float(user_res),
                        pivot=chosen["pivot"],
                        rsi=chosen["rsi"],
                        ind=chosen_ind,
                        trade_dir=trade_dir,
                    )

            if st.session_state.last_entry_plan:
                plan = st.session_state.last_entry_plan
                st.markdown(f"""
                    <div class="signal-card" style="text-align:left;">
                        <h3 style="color:#FFD700 !important;">🧠 AI Setup & Entry Plan ({chosen['name']})</h3>
                        <p><b>Setup Model:</b> {plan.get('model', '-')} | <b>Option Bias:</b> {plan.get('option_bias', '-')}</p>
                        <p><b>Practice Entry Zone:</b> <code>{plan.get('entry', '-')}</code></p>
                        <p><b>Stop-Loss (SL):</b> <code>{plan.get('sl', '-')}</code> | <b>Target:</b> <code>{plan.get('target', '-')}</code></p>
                        <p style="color:#E0B0FF;"><b>Study Checklist:</b> {plan.get('checklist', '-')}</p>
                    </div>
                """, unsafe_allow_html=True)

        # =========================================================
        # PAGE 3: RISK & OPTION CALCULATOR + STRIKE PICKER
        # =========================================================
        elif nav_page == "🧮 Risk & Option Calc":
            st.subheader("🎯 ATM / ITM / OTM Option Strike Picker (Study Helper)")
            st.caption(f"Spot Price: `{chosen['price']:,.2f}` | Strike Step: `{strike_step}` pts")

            sp1, sp2, sp3 = st.columns(3)
            with sp1:
                st.markdown("**ATM Strikes**")
                st.write(f"• `{strikes_info['atm']} CE`")
                st.write(f"• `{strikes_info['atm']} PE`")
            with sp2:
                st.markdown("**ITM Strikes (Study)**")
                st.write(f"• `{strikes_info['itm_ce']} CE`")
                st.write(f"• `{strikes_info['itm_pe']} PE`")
            with sp3:
                st.markdown("**OTM Strikes (Study)**")
                st.write(f"• `{strikes_info['otm_ce']} CE`")
                st.write(f"• `{strikes_info['otm_pe']} PE`")

            strike_choices = [
                f"{strikes_info['atm']} CE",
                f"{strikes_info['atm']} PE",
                f"{strikes_info['itm_ce']} CE",
                f"{strikes_info['itm_pe']} PE",
                f"{strikes_info['otm_ce']} CE",
                f"{strikes_info['otm_pe']} PE",
            ]
            picked_strike = st.selectbox("Select Strike to Send to Journal", strike_choices)
            if st.button("📌 Use Selected Strike in Journal"):
                st.session_state.selected_strike_label = picked_strike
                st.session_state.selected_strike_bias = "CE" if picked_strike.endswith("CE") else "PE"
                st.success(f"Selected `{picked_strike}` for Journal! Open '📓 Journal & AI Review' from sidebar.")

            st.markdown("---")
            st.subheader("🧮 Option Strike & Risk Position Calculator (Study Tool)")
            rc1, rc2, rc3, rc4 = st.columns(4)
            with rc1:
                cap_val = st.number_input("Virtual Capital (₹)", min_value=1000.0, value=100000.0, step=5000.0)
            with rc2:
                risk_pct = st.number_input("Max Risk per Trade (%)", min_value=0.2, max_value=10.0, value=1.0, step=0.2)
            with rc3:
                opt_sl_pts = st.number_input("Option SL Points", min_value=2.0, value=15.0, step=1.0)
            with rc4:
                lot_sz = st.number_input("Lot Size (Qty / Lot)", min_value=1, value=NIFTY_LOT_SIZE, step=1)

            max_loss_rs = cap_val * (risk_pct / 100.0)
            risk_per_lot = opt_sl_pts * lot_sz
            suggested_lots = max(1, int(math.floor(max_loss_rs / risk_per_lot))) if risk_per_lot > 0 else 1
            suggested_qty = suggested_lots * lot_sz

            rk1, rk2, rk3, rk4 = st.columns(4)
            rk1.metric("ATM Strike", f"{strikes_info['atm']} CE / PE")
            rk2.metric("Max Allowed Loss", f"₹{max_loss_rs:,.2f}")
            rk3.metric("Suggested Lots", f"{suggested_lots} Lot")
            rk4.metric("Total Qty", f"{suggested_qty}")

        # =========================================================
        # PAGE 4: JOURNAL & AI REVIEW
        # =========================================================
        elif nav_page == "📓 Journal & AI Review":
            st.subheader("✅ Pre-Trade Discipline Checklist & Virtual Journal")
            c1, c2, c3, c4 = st.columns(4)
            chk1 = c1.checkbox("Support/Resistance മാർക്ക് ചെയ്തു")
            chk2 = c2.checkbox("Stop-Loss മുൻകൂട്ടി നിശ്ചയിച്ചു")
            chk3 = c3.checkbox("ഇന്നത്തെ 1-ട്രേഡ് പരിധി പാലിക്കുന്നു")
            chk4 = c4.checkbox("FOMO / Revenge ട്രേഡ് അല്ല")
            all_checked = chk1 and chk2 and chk3 and chk4

            if all_checked:
                st.success("🟢 Discipline Checklist Complete: പ്രാക്ടീസ് ട്രേഡ് രേഖപ്പെടുത്താൻ തയ്യാറാണ്.")
            else:
                st.warning("🟡 4 ചെക്ക്‌ബോക്സുകളും പൂർത്തിയാക്കിയാൽ അച്ചടക്കം കൂടുതൽ ഉറപ്പാക്കാം.")

            plan_dict = st.session_state.last_entry_plan or {}
            default_model = str(plan_dict.get("model", "Support / Resistance Study"))
            if st.session_state.selected_strike_label:
                default_model = f"{default_model} | {st.session_state.selected_strike_label}"

            default_bias = st.session_state.selected_strike_bias or str(plan_dict.get("option_bias", "CE"))
            if default_bias not in ["CE", "PE", "BUY", "SELL"]:
                default_bias = "CE"
            default_entry = extract_first_number(plan_dict.get("entry"), chosen["price"])
            default_sl = extract_first_number(plan_dict.get("sl"), chosen["sl"])
            default_tgt = extract_first_number(plan_dict.get("target"), chosen["target"])

            with st.form("journal_entry_form", clear_on_submit=True):
                jf1, jf2, jf3, jf4 = st.columns(4)
                j_model = jf1.text_input("Setup Model / Strike", value=default_model)
                bias_options = ["CE", "PE", "BUY", "SELL"]
                bias_idx = bias_options.index(default_bias) if default_bias in bias_options else 0
                j_bias = jf2.selectbox("Bias / Side", bias_options, index=bias_idx)
                j_entry = jf3.number_input("Entry Level", min_value=0.01, value=float(default_entry), step=5.0)
                j_qty = jf4.number_input("Quantity", min_value=1, value=int(NIFTY_LOT_SIZE), step=1)

                jf5, jf6, jf7, jf8 = st.columns(4)
                j_sl = jf5.number_input("Stop-Loss", min_value=0.0, value=float(default_sl), step=5.0)
                j_tgt = jf6.number_input("Target", min_value=0.0, value=float(default_tgt), step=5.0)
                j_rules = jf7.selectbox("Followed Rules?", ["YES", "NO"])
                j_notes = jf8.text_input("Study Note", placeholder="e.g. ATM CE bounce at S1")

                if st.form_submit_button("💾 Log Virtual Trade to Journal"):
                    add_journal_trade(
                        user_name=curr_user,
                        asset=chosen["name"],
                        setup_model=j_model.strip() or "Study Setup",
                        option_bias=j_bias,
                        entry_price=float(j_entry),
                        sl_price=float(j_sl),
                        target_price=float(j_tgt),
                        qty=int(j_qty),
                        followed_rules=j_rules,
                        notes=j_notes.strip(),
                    )
                    st.success("Virtual trade logged in journal!")
                    st.rerun()

            j_df = get_journal_df()
            if not j_df.empty:
                closed_j = j_df[j_df["status"] == "CLOSED"]
                total_pnl = float(closed_j["pnl"].sum()) if not closed_j.empty else 0.0
                win_rate = (float((closed_j["pnl"] > 0).sum()) / len(closed_j) * 100) if not closed_j.empty else 0.0
                rule_comp = float((j_df["followed_rules"] == "YES").sum()) / len(j_df) * 100

                jm1, jm2, jm3, jm4 = st.columns(4)
                jm1.metric("Total Journal Trades", f"{len(j_df)}")
                jm2.metric("Realized P&L", f"₹{total_pnl:,.2f}")
                jm3.metric("Win Rate", f"{win_rate:.1f}%")
                jm4.metric("Rule Discipline", f"{rule_comp:.0f}%")

                open_j = j_df[j_df["status"] == "OPEN"]
                if not open_j.empty:
                    st.markdown("#### 🟢 Open Journal Trades (Close ചെയ്യാൻ Exit Price നൽകുക)")
                    for _, r in open_j.iterrows():
                        oc1, oc2, oc3, oc4 = st.columns([2.6, 1.5, 1.5, 1.4])
                        oc1.write(f"**#{r['id']} {r['asset']} ({r['option_bias']})** | Entry: `{r['entry_price']}` x `{r['qty']}` | {r['setup_model']}")
                        ex_val = oc2.number_input("Exit Price", min_value=0.01, value=float(r["entry_price"]), step=5.0, key=f"j_exit_{r['id']}")
                        oc3.caption(f"SL: `{r['sl_price']}` | Tgt: `{r['target_price']}`")
                        if oc4.button("✅ Close", key=f"j_close_{r['id']}"):
                            p_val = close_journal_trade(int(r["id"]), float(ex_val))
                            st.success(f"Trade #{r['id']} closed | P&L: ₹{p_val:,.2f}")
                            st.rerun()

                st.dataframe(j_df, use_container_width=True)

            st.markdown("---")
            st.subheader("📝 AI End-of-Day Mistake & Discipline Reviewer")
            if st.button("🔍 Generate AI Journal & Mistake Review"):
                with st.spinner("Reviewing your journal trades & discipline..."):
                    review_md = get_ai_mistake_review(j_df)
                st.markdown(review_md)