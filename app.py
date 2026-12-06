import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
import yfinance as yf
from groq import Groq
from streamlit_autorefresh import st_autorefresh

# --- 1. CONFIG & SETTINGS ---
st.set_page_config(page_title="PAICHI AI TRADING v11.0", layout="wide")
st_autorefresh(interval=60000, key="auto_refresh")

GST = timezone(timedelta(hours=4))
IST = timezone(timedelta(hours=5, minutes=30))

WA_PHONE = st.secrets.get("WA_PHONE", "971551347989")
WA_API_KEY = st.secrets.get("WA_API_KEY", "7463030")
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY", "")
TEXT_GROQ_MODEL = "openai/gpt-oss-120b"

USERS = st.secrets.get("TERMINAL_USERS", {
    "faisal": "faisal147",
    "shabana": "shabana123",
    "admin": "paichi786",
})

# --- 2. PERMANENT FILE MEMORY & DAILY KILL SWITCH ---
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


# --- 3. PREMIUM FINTECH DESIGN ---
st.markdown("""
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
        margin-bottom: 20px;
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


# --- 4. WHATSAPP ENGINE ---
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


# --- 5. TECHNICAL INDICATORS ENGINE ---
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


# --- 6. AI SIGNAL & ENTRY AGENT ENGINE ---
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
                "entry": f"{max(user_sup, spot_price - atr_buf * 0.4):.1f} - {spot_price:.1f}",
                "sl": f"{spot_price - atr_buf:.1f}",
                "target": f"{user_res:.1f}",
                "checklist": "കാൻഡിൽ ക്ലോസിംഗ് കൺഫർമേഷൻ ഇല്ലാതെ എൻട്രി എടുക്കരുത്; 1-ട്രേഡ് നിയമം പാലിക്കുക.",
            }
        if trade_dir == "PE / Bearish Setup" or (trade_dir == "Auto (AI Decide)" and spot_price < pivot and ind["ema9"] < ind["ema21"]):
            return {
                "model": "Resistance Rejection / Bearish Breakdown",
                "option_bias": "PE",
                "entry": f"{spot_price:.1f} - {min(user_res, spot_price + atr_buf * 0.4):.1f}",
                "sl": f"{spot_price + atr_buf:.1f}",
                "target": f"{user_sup:.1f}",
                "checklist": "റെസിസ്റ്റൻസ് റിജക്ഷൻ ഉറപ്പാക്കിയ ശേഷം മാത്രം പരിഗണിക്കുക; SL കർശനമായി പാലിക്കുക.",
            }
        return {
            "model": "No-Trade / Sideways Range Wait",
            "option_bias": "WAIT",
            "entry": f"Wait near Support {user_sup:.1f} or Resistance {user_res:.1f}",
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
    3) Entry zone/level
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
        "entry": f"{user_sup:.1f} / {user_res:.1f}",
        "sl": f"{user_sup - ind['atr']:.1f}",
        "target": f"{user_res:.1f}",
        "checklist": "ലെവലുകൾ കൃത്യമായി പരിശോധിച്ച് 1-ട്രേഡ് അച്ചടക്കം പാലിക്കുക.",
    }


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


# --- 7. MAIN APP ---
if not st.session_state.auth:
    st.markdown('<div style="text-align:center; padding-top:50px;"><h1>🔐 PAICHI AI TRADING TERMINAL</h1></div>', unsafe_allow_html=True)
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
    ist_now = datetime.now(IST).strftime("%d %b %Y | %I:%M:%S %p IST")
    gst_now = datetime.now(GST).strftime("%I:%M %p GST")

    st.markdown(f"""
        <div class="terminal-banner">
            <span style="font-size:24px; color:#FFD700; font-weight:800;">🚀 PAICHI AI TRADING TERMINAL v11.0</span><br>
            <span style="font-size:13px; color:#E0B0FF;">Welcome, {curr_user.capitalize()} | 🕒 {ist_now} ({gst_now})</span>
        </div>
    """, unsafe_allow_html=True)

    # Sidebar Controls
    st.sidebar.subheader("⚙️ Terminal Controls")
    focus_nifty_only = st.sidebar.toggle("🎯 Nifty 50 Focus Mode Only", value=True)
    auto_wa_alerts = st.sidebar.toggle("📲 WhatsApp Signal Alerts", value=True)

    kill_locked = get_kill_switch_status()
    if kill_locked:
        st.error("🛑 **DAILY KILL SWITCH ACTIVE:** ഇന്നത്തെ 1 ട്രേഡ് പരിധി പൂർത്തിയായി. പുതിയ അലേർട്ടുകൾ ലോക്ക് ചെയ്തിരിക്കുന്നു.")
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

    if st.sidebar.button("Logout"):
        st.session_state.auth = False
        st.rerun()

    symbols_map = {"Nifty 50": "^NSEI"} if focus_nifty_only else {
        "Nifty 50": "^NSEI",
        "Bank Nifty": "^NSEBANK",
        "India VIX": "^INDIAVIX",
    }

    markets = get_market_advisor(symbols_map)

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

    # --- LIVE DISPLAY ---
    st.subheader("📊 Live AI Market Signals & Indicators (Study Only)")
    if markets:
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

        # --- INTRADAY CHART WITH EMA & USER LEVELS ---
        st.markdown("---")
        selected_chart_asset = st.selectbox("📈 Select Chart View", [m["name"] for m in markets])
        chosen = next((m for m in markets if m["name"] == selected_chart_asset), markets[0])
        chosen_ind = chosen["indicators"]
        hist_df = chosen["history"]
        time_col = "Datetime" if "Datetime" in hist_df.columns else hist_df.columns[0]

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
                plan = get_ai_entry_plan(
                    asset_name=chosen["name"],
                    spot_price=chosen["price"],
                    user_sup=float(user_sup),
                    user_res=float(user_res),
                    pivot=chosen["pivot"],
                    rsi=chosen["rsi"],
                    ind=chosen_ind,
                    trade_dir=trade_dir,
                )
            st.markdown(f"""
                <div class="signal-card" style="text-align:left;">
                    <h3 style="color:#FFD700 !important;">🧠 AI Setup & Entry Plan ({chosen['name']})</h3>
                    <p><b>Setup Model:</b> {plan.get('model', '-')} | <b>Bias:</b> {plan.get('option_bias', '-')}</p>
                    <p><b>Practice Entry Zone:</b> <code>{plan.get('entry', '-')}</code></p>
                    <p><b>Stop-Loss (SL):</b> <code>{plan.get('sl', '-')}</code> | <b>Target:</b> <code>{plan.get('target', '-')}</code></p>
                    <p style="color:#E0B0FF;"><b>Study Checklist:</b> {plan.get('checklist', '-')}</p>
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

        fig.add_hline(y=float(user_res), line_dash="dash", line_color="#00FF88", annotation_text="Your Resistance")
        fig.add_hline(y=float(user_sup), line_dash="dash", line_color="#FF4B4B", annotation_text="Your Support")
        fig.add_hline(y=chosen["pivot"], line_dash="dot", line_color="#FFD700", annotation_text="Pivot")

        fig.update_layout(
            title=f"{chosen['name']} 5-Min Chart (EMA 9/21 + Support/Resistance)",
            xaxis_rangeslider_visible=False,
            template="plotly_dark",
            height=440,
            margin=dict(l=10, r=10, t=40, b=10),
        )
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.warning("Fetching Live Market Data... മാർക്കറ്റ് അവധി ദിവസമാണെങ്കിൽ അവസാന ക്ലോസിങ് ഡാറ്റ ലോഡ് ആകുന്നതാണ്.")