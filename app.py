import sqlite3
from datetime import datetime, timezone, timedelta
import streamlit as st
import pandas as pd
import plotly.express as px

st.set_page_config(page_title="Virtual Trader & AI Movement", layout="wide")

GST = timezone(timedelta(hours=4))
DB_NAME = "virtual_trading.db"
INITIAL_CAPITAL = 100000.0


# --- 1. DATABASE SETUP (SQLite) ---
def init_db():
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            entry_price REAL NOT NULL,
            qty INTEGER NOT NULL,
            stop_loss REAL DEFAULT 0,
            target_price REAL DEFAULT 0,
            exit_price REAL,
            pnl REAL DEFAULT 0,
            status TEXT DEFAULT 'OPEN',
            note TEXT DEFAULT ''
        )
    """)
    conn.commit()
    conn.close()


def add_virtual_trade(symbol, side, entry_price, qty, stop_loss, target_price, note):
    today_str = datetime.now(GST).strftime("%Y-%m-%d")
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO trades (trade_date, symbol, side, entry_price, qty, stop_loss, target_price, status, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
    """, (today_str, symbol, side, entry_price, qty, stop_loss, target_price, note))
    conn.commit()
    conn.close()


def close_virtual_trade(trade_id, side, entry_price, exit_price, qty):
    if side == "BUY":
        pnl = (exit_price - entry_price) * qty
    else:
        pnl = (entry_price - exit_price) * qty

    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        UPDATE trades
        SET exit_price = ?, pnl = ?, status = 'CLOSED'
        WHERE id = ?
    """, (exit_price, pnl, trade_id))
    conn.commit()
    conn.close()
    return pnl


def get_all_trades():
    conn = sqlite3.connect(DB_NAME)
    df = pd.read_sql_query("SELECT * FROM trades ORDER BY id DESC", conn)
    conn.close()
    return df


# --- 2. AI / LEVEL MOVEMENT HELPER ---
def analyze_market_levels(symbol, spot_price, support, resistance):
    if spot_price <= support:
        zone = "Support Zone (ബൗൺസ്/ബ്രേക്ക്ഡൗൺ ശ്രദ്ധിക്കുക)"
        idea = "സപ്പോർട്ടിന് മുകളിൽ നിലനിൽക്കുന്നുണ്ടോ എന്നും Stop-Loss കൃത്യമാണോ എന്നും പരിശോധിക്കുക."
    elif spot_price >= resistance:
        zone = "Resistance Zone (ബ്രേക്ക്ഔട്ട്/റിജക്ഷൻ ശ്രദ്ധിക്കുക)"
        idea = "റെസിസ്റ്റൻസ് മറികടക്കുന്നുണ്ടോ അതോ അവിടെ നിന്ന് തിരിയുന്നുണ്ടോ എന്ന് ചാർട്ടിൽ ഉറപ്പിക്കുക."
    else:
        zone = "Middle Range (സപ്പോർട്ടിനും റെസിസ്റ്റൻസിനും ഇടയിൽ)"
        idea = "ഇടയിലുള്ള നോ-ട്രേഡ്/സൈഡ്‌വേസ് മേഖലയിൽ തിടുക്കപ്പെട്ട് എൻട്രി എടുക്കുന്നത് ഒഴിവാക്കുക."

    groq_key = st.secrets.get("GROQ_API_KEY", "")
    if groq_key:
        try:
            from groq import Groq
            client = Groq(api_key=groq_key)
            prompt = (
                f"Symbol: {symbol}, Current Price: {spot_price}, Support: {support}, Resistance: {resistance}. "
                f"Give a short, disciplined market movement note in simple Malayalam (3-4 bullet points) focusing on price action, "
                f"levels, and risk management. Do not give guaranteed buy/sell calls."
            )
            resp = client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=300,
            )
            ai_text = (resp.choices[0].message.content or "").strip()
            if ai_text:
                return zone, idea, ai_text
        except Exception:
            pass

    fallback_ai = (
        f"* **നിലവിലെ മേഖല:** {zone}\n"
        f"* **ലെവലുകൾ:** Support `{support}` | Resistance `{resistance}`\n"
        f"* **അച്ചടക്കം:** എൻട്രിക്ക് മുൻപ് Stop-Loss നിശ്ചയിക്കുക; ഒരു ദിവസം ഒറ്റ ട്രേഡ് എന്ന നിയമം പാലിക്കുക."
    )
    return zone, idea, fallback_ai


init_db()
df_trades = get_all_trades()

realized_pnl = float(df_trades[df_trades["status"] == "CLOSED"]["pnl"].sum()) if not df_trades.empty else 0.0
virtual_balance = INITIAL_CAPITAL + realized_pnl
today_str = datetime.now(GST).strftime("%Y-%m-%d")
today_count = int((df_trades["trade_date"] == today_str).sum()) if not df_trades.empty else 0

# --- 3. UI HEADER & METRICS ---
st.title("📈 Virtual Trader & AI Market Movement (Study App)")
st.caption("പഠനത്തിനും പ്രാക്ടീസിനും മാത്രമുള്ള വെർച്വൽ ട്രേഡിംഗ് ആപ്പ് (Real Money / Broker Order അല്ല)")

m1, m2, m3, m4 = st.columns(4)
m1.metric("Virtual Balance", f"₹{virtual_balance:,.2f}")
m2.metric("Realized P&L", f"₹{realized_pnl:,.2f}")
m3.metric("Trades Today", f"{today_count} / 1 (Rule)")
m4.metric("Open Positions", f"{int((df_trades['status'] == 'OPEN').sum()) if not df_trades.empty else 0}")

if today_count >= 1:
    st.warning("⚠️ ഇന്ന് ഇതിനകം 1 ട്രേഡ് എടുത്തിട്ടുണ്ട് — പഠന അച്ചടക്കത്തിനായി 'ഒറ്റ ട്രേഡ്' നിയമം ഓർമ്മിക്കുക.")

st.markdown("---")

# --- 4. MARKET MOVEMENT & AI NOTE ---
st.subheader("🧠 Market Levels & AI Movement Note")
c_s1, c_s2, c_s3, c_s4 = st.columns(4)
with c_s1:
    watch_symbol = st.text_input("Symbol / Index", value="NIFTY 50")
with c_s2:
    spot_val = st.number_input("Current / Test Price", value=25700.0, step=10.0)
with c_s3:
    sup_val = st.number_input("Support Level", value=25550.0, step=10.0)
with c_s4:
    res_val = st.number_input("Resistance Level", value=25850.0, step=10.0)

if st.button("🔍 Analyze Movement"):
    zone_txt, idea_txt, ai_note = analyze_market_levels(watch_symbol, spot_val, sup_val, res_val)
    st.info(f"**{zone_txt}** — {idea_txt}")
    st.markdown(ai_note)

st.markdown("---")

# --- 5. STOCK / POSITION TRACKER & MOVEMENT GRAPH (VIDEO STYLE) ---
st.subheader("📉 Stock / Position Tracker & Movement Graph")
pt1, pt2, pt3, pt4 = st.columns(4)
with pt1:
    tr_symbol = st.text_input("Tracker Symbol", value=watch_symbol, key="tr_sym")
with pt2:
    tr_buy_price = st.number_input("Purchase / Entry Price", min_value=0.01, value=25550.0, step=10.0, key="tr_buy")
with pt3:
    tr_curr_price = st.number_input("Current / Latest Price", min_value=0.01, value=float(spot_val), step=10.0, key="tr_curr")
with pt4:
    tr_qty = st.number_input("Quantity", min_value=1, value=1, step=1, key="tr_qty")

tr_pnl = (tr_curr_price - tr_buy_price) * tr_qty
tr_pct = ((tr_curr_price - tr_buy_price) / tr_buy_price) * 100 if tr_buy_price > 0 else 0.0
line_color = "#16a34a" if tr_curr_price >= tr_buy_price else "#dc2626"

pm1, pm2, pm3 = st.columns(3)
pm1.metric("Estimated P&L", f"₹{tr_pnl:,.2f}")
pm2.metric("Change (%)", f"{tr_pct:+.2f}%")
pm3.metric("Trend Direction", "Up / Profit 🟢" if tr_curr_price >= tr_buy_price else "Down / Loss 🔴")

step_labels = ["Day 1 (Start)", "Day 2", "Day 3", "Day 4", "Today (Latest)"]
mid_1 = tr_buy_price + (tr_curr_price - tr_buy_price) * 0.25
mid_2 = tr_buy_price + (tr_curr_price - tr_buy_price) * 0.60
mid_3 = tr_buy_price + (tr_curr_price - tr_buy_price) * 0.45
trend_df = pd.DataFrame({
    "Step": step_labels,
    "Price": [tr_buy_price, mid_1, mid_2, mid_3, tr_curr_price],
})
fig_trend = px.line(
    trend_df,
    x="Step",
    y="Price",
    markers=True,
    title=f"{tr_symbol} Price Movement ({tr_pct:+.2f}%)",
)
fig_trend.update_traces(line=dict(color=line_color, width=3), marker=dict(color=line_color, size=8))
st.plotly_chart(fig_trend, use_container_width=True)

st.markdown("---")

# --- 6. PLACE VIRTUAL TRADE ---
st.subheader("🎯 Place Virtual Trade")
with st.form("virtual_trade_form", clear_on_submit=True):
    f1, f2, f3, f4 = st.columns(4)
    t_symbol = f1.text_input("Instrument", value=watch_symbol)
    t_side = f2.selectbox("Action", ["BUY", "SELL"])
    t_entry = f3.number_input("Entry Price", min_value=0.01, value=float(spot_val), step=5.0)
    t_qty = f4.number_input("Quantity / Units", min_value=1, value=1, step=1)

    f5, f6, f7 = st.columns(3)
    t_sl = f5.number_input("Stop-Loss Price", min_value=0.0, value=0.0, step=5.0)
    t_tgt = f6.number_input("Target Price", min_value=0.0, value=0.0, step=5.0)
    t_note = f7.text_input("Setup Reason / Note", placeholder="e.g. Support bounce")

    submitted_trade = st.form_submit_button("💾 Save Virtual Trade")
    if submitted_trade:
        add_virtual_trade(
            symbol=t_symbol.strip().upper() or "NIFTY",
            side=t_side,
            entry_price=float(t_entry),
            qty=int(t_qty),
            stop_loss=float(t_sl),
            target_price=float(t_tgt),
            note=t_note.strip(),
        )
        st.success("Virtual trade saved!")
        st.rerun()

st.markdown("---")

# --- 7. OPEN & CLOSED TRADES ---
st.subheader("📊 Virtual Trade Log")
if df_trades.empty:
    st.info("ഇതുവരെ വെർച്വൽ ട്രേഡുകളൊന്നുമില്ല. മുകളിലെ ഫോം വഴി ഒരെണ്ണം ചേർത്ത് തുടങ്ങാം.")
else:
    open_df = df_trades[df_trades["status"] == "OPEN"]
    if not open_df.empty:
        st.markdown("#### 🟢 Open Trades (Close ചെയ്യാൻ Exit Price നൽകുക)")
        for _, row in open_df.iterrows():
            oc1, oc2, oc3, oc4, oc5 = st.columns([2.2, 1.5, 1.5, 1.8, 1.5])
            oc1.write(f"**#{row['id']} {row['symbol']}** ({row['side']}) | Entry: `{row['entry_price']}` x `{row['qty']}`")
            oc2.write(f"SL: `{row['stop_loss']}` | Tgt: `{row['target_price']}`")
            exit_p = oc3.number_input(
                "Exit Price",
                min_value=0.01,
                value=float(row["entry_price"]),
                step=5.0,
                key=f"exit_p_{row['id']}",
            )
            if oc4.button("✅ Close Trade", key=f"close_btn_{row['id']}"):
                pnl_val = close_virtual_trade(
                    trade_id=int(row["id"]),
                    side=row["side"],
                    entry_price=float(row["entry_price"]),
                    exit_price=float(exit_p),
                    qty=int(row["qty"]),
                )
                st.success(f"Trade #{row['id']} closed | P&L: ₹{pnl_val:,.2f}")
                st.rerun()
            oc5.caption(row["note"] or "-")

    closed_df = df_trades[df_trades["status"] == "CLOSED"].copy()
    if not closed_df.empty:
        closed_df = closed_df.sort_values(by="id", ascending=True)
        closed_df["Cumulative P&L"] = closed_df["pnl"].cumsum()
        fig_pnl = px.line(
            closed_df,
            x="id",
            y="Cumulative P&L",
            markers=True,
            title="Closed Trades Cumulative P&L Movement",
        )
        st.plotly_chart(fig_pnl, use_container_width=True)

    st.markdown("#### 📜 All Trades History")
    st.dataframe(df_trades, use_container_width=True)