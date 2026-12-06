import streamlit as st
import pandas as pd
import requests
from datetime import datetime
import yfinance as yf
import urllib.parse
import os
import json
import re
from groq import Groq
from streamlit_autorefresh import st_autorefresh

# --- 1. CONFIG & SETTINGS ---
WA_PHONE = "971551347989"
WA_API_KEY = "7463030"

# 🆕 Groq API Key (Streamlit Secrets-ൽ നിന്ന് എടുക്കുന്നു)
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY", "")
TEXT_GROQ_MODEL = "openai/gpt-oss-120b"

USERS = {"faisal": "faisal147", "shabana": "shabana123", "admin": "paichi786"}

st.set_page_config(page_title="PAICHI GOLD TRADING v9.0", layout="wide")
st_autorefresh(interval=60000, key="auto_refresh")

# --- 2. 💾 PERMANENT FILE MEMORY FUNCTION ---
def get_stored_signal(asset_name):
    filename = f"sig_{asset_name.replace(' ', '_')}.txt"
    if os.path.exists(filename):
        with open(filename, "r") as f:
            return f.read().strip()
    return ""

def save_signal_to_file(asset_name, signal_text):
    filename = f"sig_{asset_name.replace(' ', '_')}.txt"
    with open(filename, "w") as f:
        f.write(signal_text)

# --- 3. 🎨 PREMIUM DESIGN ---
st.markdown("""
    <style>
    .stApp { background: linear-gradient(135deg, #2D0844, #4B0082, #1A0521); color: #fff; }
    [data-testid="stSidebar"] { background: rgba(0,0,0,0.85) !important; }
    .stButton>button { background-color: #FFD700; color: #000; border-radius: 10px; font-weight: bold; width: 100%; height: 50px; font-size: 18px; }
    .terminal-banner { background: rgba(255, 255, 255, 0.05); padding: 25px; border-radius: 15px; border-left: 10px solid #FFD700; margin-bottom: 25px; text-align: center; }
    .purple-box { background: rgba(255, 255, 255, 0.05); padding: 25px; border-radius: 25px; border: 2px solid rgba(255, 215, 0, 0.3); text-align: center; margin-bottom: 20px; }
    h1, h2, h3, p, label { color: white !important; font-weight: bold !important; }
    </style>
    """, unsafe_allow_html=True)

if 'auth' not in st.session_state: st.session_state.auth = False
if 'user' not in st.session_state: st.session_state.user = ""

# --- 4. 🚀 CALLMEBOT ENGINE ---
def send_callmebot_whatsapp(message_text):
    url = f"https://api.callmebot.com/whatsapp.php?phone={WA_PHONE}&text={urllib.parse.quote(message_text)}&apikey={WA_API_KEY}"
    try:
        response = requests.get(url, timeout=10)
        return response.status_code == 200
    except:
        return False

# --- 5. 📈 AI TRADING ADVISOR ENGINE (NEW) ---
def get_ai_trading_signal(asset_name, last_price, rsi, pivot, prev_close):
    """
    AI-യെ വിളിച്ച് സിഗ്നൽ എടുക്കുന്നു. AI ലഭ്യമല്ലെങ്കിൽ പഴയ രീതിയിലേക്ക് മാറും.
    """
    if not GROQ_API_KEY:
        return None # AI ഇല്ലെങ്കിൽ പഴയ രീതി ഉപയോഗിക്കും

    prompt = f"""
    You are an expert AI Stock Market Agent. Analyze the following data for {asset_name}:
    - Current Price: {last_price:.2f}
    - Previous Close: {prev_close:.2f}
    - Pivot Point: {pivot:.2f}
    - RSI (14): {rsi:.2f}

    Based on this data, decide whether to BUY, SELL, or WAIT.
    Return ONLY a valid JSON object in this exact format (no markdown):
    {{"signal": "BUY", "reason": "Short reason in Malayalam (max 10 words)"}}
    """
    
    try:
        client = Groq(api_key=GROQ_API_KEY)
        resp = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=100
        )
        raw_out = resp.choices[0].message.content.strip()
        json_match = re.search(r"\{.*\}", raw_out, re.DOTALL)
        if json_match:
            parsed = json.loads(json_match.group(0))
            return parsed # {"signal": "BUY", "reason": "..."}
    except Exception as e:
        print(f"AI Error: {e}")
        return None

def get_triple_advisor():
    try:
        symbols = {"Nifty 50": "^NSEI", "Bank Nifty": "^NSEBANK", "Crude Fut": "CL=F"}
        results = []
        for name, sym in symbols.items():
            df = yf.Ticker(sym).history(period="5d", interval="5m")
            if df.empty: continue
            
            last_p = df['Close'].iloc[-1]
            prev_close = df['Close'].iloc[-2]
            h, l, c = df['High'].iloc[-2], df['Low'].iloc[-2], df['Close'].iloc[-2]
            pivot = (h + l + c) / 3
            
            delta = df['Close'].diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
            rsi = 100 - (100 / (1 + (gain / loss).iloc[-1]))
            
            # 🆕 AI-യെ വിളിക്കുന്നു
            ai_decision = get_ai_trading_signal(name, last_p, rsi, pivot, prev_close)
            
            if ai_decision:
                signal = ai_decision.get("signal", "WAIT")
                reason = ai_decision.get("reason", "AI analyzed.")
            else:
                # AI ഇല്ലെങ്കിൽ പഴയ രീതി (Fallback)
                reason = "Rule-based analysis."
                if last_p > pivot and rsi > 55: signal = "BUY"
                elif last_p < pivot and rsi < 45: signal = "SELL"
                else: signal = "WAIT"
            
            if signal == "BUY": color, icon = "#00FF00", "🚀"
            elif signal == "SELL": color, icon = "#FF3131", "📉"
            else: color, icon = "#FFFF00", "⚖️"
            
            if name == "Crude Fut": 
                last_p = last_p * 83.5 * 1.15
                
            results.append({
                "name": name, "price": last_p, "signal": signal, 
                "reason": reason, "rsi": rsi, "color": color, "icon": icon
            })
        return results
    except Exception as e:
        print(f"Data Error: {e}")
        return None

# --- 6. MAIN APP ---
if not st.session_state.auth:
    st.markdown('<div style="text-align:center; padding-top:50px;"><h1>🔐 PAICHI TRADING BOT LOGIN</h1></div>', unsafe_allow_html=True)
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        u = st.text_input("Username").lower()
        p = st.text_input("Password", type="password")
        if st.button("LOGIN TO TERMINAL"):
            if USERS.get(u) == p:
                st.session_state.auth, st.session_state.user = True, u
                st.rerun()
            else: st.error("Access Denied!")
else:
    curr_user = st.session_state.user
    
    st.markdown(f'''<div class="terminal-banner">
        <span style="font-size:24px; color: #FFD700; font-weight:bold;">🚀 PAICHI AI TRADING TERMINAL v9.0</span><br>
        <span style="font-size:14px; color:#E0B0FF;">Welcome, {curr_user.capitalize()} | 🤖 AI Engine Auto-Alerts Enabled</span>
    </div>''', unsafe_allow_html=True)

    if st.sidebar.button("Logout"): 
        st.session_state.auth = False
        st.rerun()

    markets = get_triple_advisor()
    
    # --- 🤖 AUTOMATIC ALERT CHECKER (PERMANENT) ---
    if markets:
        for m in markets:
            asset_name = m["name"]
            current_signal = m["signal"]
            paya_signal = get_stored_signal(asset_name)
            
            if paya_signal != current_signal:
                now_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                auto_msg = (
                    f"{m['icon']} *AI SIGNAL ALERT* {m['icon']}\n\n"
                    f"📦 *Asset:* {asset_name}\n"
                    f"🚦 *Signal:* {current_signal}\n"
                    f"💰 *Price:* ₹{m['price']:,.2f}\n"
                    f"📊 *RSI:* {m['rsi']:.2f}\n"
                    f"🧠 *AI Reason:* {m['reason']}\n" # 🆕 AI ന്റെ കാരണം
                    f"⏰ *Time:* {now_time}\n\n"
                    f"🤖 _Paichi AI Engine_"
                )
                send_callmebot_whatsapp(auto_msg)
                save_signal_to_file(asset_name, current_signal)

    # --- LIVE DISPLAY ---
    st.subheader("Live AI Market Signals (Auto-Updates Every 60s)")
    if markets:
        cols = st.columns(3)
        for i, m in enumerate(markets):
            with cols[i]:
                st.markdown(f"""<div class="purple-box" style="border-color: {m['color']} !important;">
                    <h2 style="color:#E0B0FF !important;">{m["name"]}</h2>
                    <h1 style="color:{m["color"]} !important; font-size:48px;">{m["signal"]}</h1>
                    <h1 style="color:#FFD700 !important; font-size:38px;">₹{m["price"]:,.2f}</h1>
                    <span style="color:#aaa; font-size:14px;">RSI: {m["rsi"]:.2f}</span><br>
                    <span style="color:#FFD700; font-size:13px; font-style:italic;">🧠 {m["reason"]}</span>
                </div>""", unsafe_allow_html=True)
    else:
        st.warning("Fetching AI Market Data...")