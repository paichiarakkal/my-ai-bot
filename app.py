import json
import streamlit as st
import yfinance as yf
from groq import Groq

# പേജ് സെറ്റപ്പ്
st.set_page_config(page_title="Stock Market AI Agent", page_icon="📈")
st.title("📈 Stock Market AI Agent (Groq)")

# Streamlit Secrets-ൽ നിന്ന് API Key എടുക്കുന്നു
client = Groq(api_key=st.secrets["GROQ_API_KEY"])


# 1. സ്റ്റോക്ക് വില എടുക്കാനുള്ള ടൂൾ (Python Function)
def get_stock_price(ticker: str) -> str:
    """ഒരു സ്റ്റോക്കിന്റെ (ഉദാ: AAPL, RELIANCE.NS) നിലവിലെ വിലയും വിവരങ്ങളും നൽകുന്നു."""
    stock = yf.Ticker(ticker)
    info = stock.info
    data = {
        "symbol": ticker.upper(),
        "name": info.get("shortName"),
        "current_price": info.get("currentPrice"),
        "previous_close": info.get("previousClose"),
        "pe_ratio": info.get("trailingPE"),
        "currency": info.get("currency"),
    }
    return json.dumps(data)


# 2. Groq-ന് മനസ്സിലാകുന്ന രീതിയിൽ ടൂൾ നിർവചിക്കുന്നു
tools = [{
    "type": "function",
    "function": {
        "name": "get_stock_price",
        "description": (
            "ഒരു കമ്പനിയുടെ സ്റ്റോക്ക് ടിക്കർ (ഉദാഹരണത്തിന് AAPL, TSLA,"
            " RELIANCE.NS) നൽകി നിലവിലെ വിലയും P/E റേഷ്യോയും എടുക്കുക."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": (
                        "സ്റ്റോക്ക് ടിക്കർ സിംബൽ (ഇന്ത്യൻ സ്റ്റോക്കുകൾക്ക് .NS"
                        " ചേർക്കുക)"
                    ),
                }
            },
            "required": ["ticker"],
        },
    },
}]

# യൂസർ ഇൻപുട്ട്
user_query = st.text_input(
    "ഏത് സ്റ്റോക്കിനെക്കുറിച്ചാണ് അറിയേണ്ടത്? (ഉദാ: Reliance, Apple വില"
    " പരിശോധിക്കുക)"
)

if st.button("വിശകലനം ചെയ്യുക") and user_query:
    with st.spinner("ഡാറ്റ ശേഖരിക്കുന്നു..."):
        messages = [
            {
                "role": "system",
                "content": (
                    "നീ ഒരു സ്റ്റോക്ക് മാർക്കറ്റ് അനലിസ്റ്റ് ഏജന്റാണ്. ആവശ്യമുള്ളപ്പോൾ"
                    " ടൂൾ ഉപയോഗിച്ച് കൃത്യമായ വില എടുക്കുക. നിക്ഷേപ ഉപദേശങ്ങൾ"
                    " നൽകരുത്, ഡാറ്റ മാത്രം ലളിതമായി വിശദീകരിക്കുക."
                ),
            },
            {"role": "user", "content": user_query},
        ]

        # ആദ്യത്തെ API കോൾ (ഏജന്റ് ടൂൾ വിളിക്കണോ എന്ന് തീരുമാനിക്കുന്നു)
        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",  # Groq-ൽ ലഭ്യമായ ശക്തമായ മോഡൽ
            messages=messages,
            tools=tools,
            tool_choice="auto",
        )

        response_message = response.choices[0].message
        tool_calls = response_message.tool_calls

        # ഏജന്റ് ടൂൾ വിളിക്കാൻ തീരുമാനിച്ചാൽ
        if tool_calls:
            messages.append(response_message)
            for tool_call in tool_calls:
                args = json.loads(tool_call.function.arguments)
                tool_result = get_stock_price(ticker=args["ticker"])

                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": tool_call.function.name,
                    "content": tool_result,
                })

            # ടൂളിൽ നിന്ന് കിട്ടിയ ഡാറ്റ വെച്ച് അവസാന ഉത്തരം തയ്യാറാക്കുന്നു
            final_response = client.chat.completions.create(
                model="openai/gpt-oss-120b", messages=messages
            )
            st.write(final_response.choices[0].message.content)
        else:
            st.write(response_message.content)
