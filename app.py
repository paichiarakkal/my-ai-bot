import streamlit as st
import yfinance as yf
import pandas as pd
from groq import Groq
from datetime import datetime, timezone, timedelta

# നിങ്ങളുടെ Groq API Key
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY", "")
TEXT_GROQ_MODEL = "openai/gpt-oss-120b"

def analyze_stock_with_ai(ticker_symbol, groq_key):
    try:
        # 1. Yahoo Finance-ൽ നിന്ന് ഡാറ്റ എടുക്കുന്നു
        stock = yf.Ticker(ticker_symbol)
        hist = stock.history(period="1mo") # കഴിഞ്ഞ ഒരു മാസത്തെ ഡാറ്റ
        
        if hist.empty:
            return f"❌ '{ticker_symbol}' എന്ന സ്റ്റോക്കിനെക്കുറിച്ച് വിവരങ്ങൾ കണ്ടെത്താനായില്ല. ശരിയായ സിംബൽ ആണോ എന്ന് പരിശോധിക്കുക (ഉദാ: AAPL, TSLA)."

        # 2. പ്രധാന വിവരങ്ങൾ കണക്കാക്കുന്നു
        current_price = hist['Close'].iloc[-1]
        start_price = hist['Close'].iloc[0]
        price_change = ((current_price - start_price) / start_price) * 100
        high_price = hist['High'].max()
        low_price = hist['Low'].min()

        # 3. AI-ക്ക് വിവരങ്ങൾ നൽകി വിശകലനം ചെയ്യുന്നു
        prompt = f"""
        You are an expert Stock Market AI Agent. Analyze the following data for {ticker_symbol} over the last 1 month:
        - Current Price: ${current_price:.2f}
        - 1-Month Price Change: {price_change:.2f}%
        - 1-Month High: ${high_price:.2f}
        - 1-Month Low: ${low_price:.2f}
        
        Provide a brief analysis (maximum 100 words) in Malayalam. Include:
        1. The current trend (Bullish/Bearish).
        2. A simple suggestion (Buy/Sell/Hold).
        3. A disclaimer that this is not financial advice.
        """

        client = Groq(api_key=groq_key)
        response = client.chat.completions.create(
            model=TEXT_GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=300
        )
        
        ai_analysis = response.choices[0].message.content
        
        # 4. ഫലങ്ങൾ തിരികെ നൽകുന്നു
        return {
            "symbol": ticker_symbol.upper(),
            "price": current_price,
            "change": price_change,
            "high": high_price,
            "low": low_price,
            "analysis": ai_analysis
        }

    except Exception as e:
        return f"⚠️ എറർ: {str(e)}"

# --- മെയിൻ ആപ്പിൽ ഈ ഭാഗം ചേർക്കുക ---
def render_stock_agent_page(user_flags):
    st.title("📈 AI Stock Market Agent")
    st.write("ഏതെങ്കിലും ഒരു സ്റ്റോക്കിന്റെ സിംബൽ നൽകുക (ഉദാ: AAPL, MSFT, TSLA). AI അതിന്റെ ഡാറ്റ വിശകലനം ചെയ്ത് ഒരു റിപ്പോർട്ട് തരും.")

    if not user_flags.get("ai_enabled", True):
        st.warning("🚫 ഈ അക്കൗണ്ടിൽ AI ഫീച്ചറുകൾ ഓഫ് ആണ്.")
        return

    # സ്റ്റോക്ക് സിംബൽ ഇൻപുട്ട്
    ticker = st.text_input("Enter Stock Symbol (e.g., AAPL):").strip().upper()

    if st.button("🔍 Analyze Stock"):
        if not ticker:
            st.error("ദയവായി ഒരു സ്റ്റോക്ക് സിംബൽ നൽകുക.")
        else:
            with st.spinner(f"{ticker} ന്റെ ഡാറ്റ വിശകലനം ചെയ്യുന്നു..."):
                result = analyze_stock_with_ai(ticker, GROQ_API_KEY)

                if isinstance(result, str):
                    st.error(result) # എറർ ഉണ്ടെങ്കിൽ കാണിക്കുക
                else:
                    # ഡാറ്റ കാർഡുകളായി കാണിക്കുന്നു
                    c1, c2, c3 = st.columns(3)
                    c1.metric(label=f"{result['symbol']} Price", value=f"${result['price']:.2f}")
                    c2.metric(label="1-Month Change", value=f"{result['change']:.2f}%")
                    c3.metric(label="1-Month High / Low", value=f"${result['high']:.2f} / ${result['low']:.2f}")

                    # AI വിശകലനം
                    st.markdown(f"""
                    <div class="glass-card" style="text-align: left; padding: 20px; border-left: 5px solid #00FF00; margin-top: 20px;">
                        <h4 style="color: #00FF00;">🤖 AI Agent Analysis:</h4>
                        <p style="color: #FFFFFF; font-size: 16px; line-height: 1.6;">{result['analysis']}</p>
                    </div>
                    """, unsafe_allow_html=True)

# --- ഈ ഭാഗം നിങ്ങളുടെ മെനു ലിസ്റ്റിൽ ചേർക്കുക ---
# menu = ["🏠 Dashboard", "💰 Add Entry", "📅 Calendar", "📊 Report", "🔍 History", "🤝 Debt Tracker", "🤖 AI Chat", "🧠 My AI Buddy", "📈 Stock Agent"]
# ...
# elif page == "📈 Stock Agent":
#     render_stock_agent_page(user_flags)