"""
DeFi Efficiency Dashboard
Monitors high-utilization, low-impermanent-loss liquidity pools
on Velodrome (Optimism) and Aerodrome (Base)
"""

import streamlit as st
import requests
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

# =============================================================================
# CONFIGURATION & STYLING
# =============================================================================

st.set_page_config(
    layout="wide",
    page_title="DeFi Efficiency Dashboard",
    initial_sidebar_state="expanded",
    page_icon="📊"
)

# Custom Dark Theme CSS
st.markdown("""
<style>
    .stApp { background-color: #0e1117; }
    .main-header {
        font-size: 2.5rem; font-weight: 700; text-align: center;
        background: linear-gradient(90deg, #00d4ff, #7c3aed);
        -webkit-background-clip: text; -webkit-text-fill-color: transparent;
        margin-bottom: 0.5rem;
    }
    .metric-box {
        background-color: #1e293b; border: 1px solid #334155;
        border-radius: 10px; padding: 1rem; text-align: center;
    }
    .trend-up { color: #10b981; }
    .trend-down { color: #ef4444; }
    /* Hide Streamlit Footer */
    footer {visibility: hidden;}
</style>
""", unsafe_allow_html=True)

# =============================================================================
# CONSTANTS & ENDPOINTS
# =============================================================================

ENDPOINTS = {
    "Optimism (Velodrome)": "https://api.thegraph.com/subgraphs/name/velodrome-finance/velodrome-optimism",
    "Base (Aerodrome)": "https://api.thegraph.com/subgraphs/name/aerodrome-finance/aerodrome-base"
}

GECKO_NETWORK_MAP = {
    "Optimism (Velodrome)": "optimism",
    "Base (Aerodrome)": "base"
}

STABLECOINS = ["USDC", "USDT", "DAI", "USDC.e", "DAI.e", "FRAX", "LUSD", "USDbC", "crvUSD"]

# GraphQL Query structure as requested
GRAPHQL_QUERY = """
query GetTopPools($orderBy: String!, $orderDirection: String!, $first: Int!) {
  pools(orderBy: $orderBy, orderDirection: $orderDirection, first: $first) {
    id
    token0 { symbol }
    token1 { symbol }
    reserve0
    reserve1
    liquidity
    token0Price
    token1Price
  }
}
"""

# =============================================================================
# DATA FETCHING FUNCTIONS (CACHED & PARALLEL)
# =============================================================================

@st.cache_data(ttl=600)
def fetch_subgraph_pools(network_key: str):
    """Fetch top 50 pools by TVL from the Subgraph."""
    url = ENDPOINTS[network_key]
    
    # We order by liquidity to approximate TVL, as raw TVL fields often vary in subgraph schemas
    payload = {
        "query": GRAPHQL_QUERY,
        "variables": {
            "orderBy": "liquidity",
            "orderDirection": "desc",
            "first": 50
        }
    }
    
    try:
        response = requests.post(url, json=payload, timeout=30)
        if response.status_code == 200:
            data = response.json()
            if "data" in data and "pools" in data["data"]:
                return data["data"]["pools"]
    except Exception as e:
        st.error(f"Subgraph Error: {e}")
    return []

@st.cache_data(ttl=600)
def fetch_geckoterminal_data(network_key, pool_address):
    """
    Fetches Volume and OHLCV data from GeckoTerminal.
    Returns a tuple: (volume_24h, ohlcv_list)
    """
    gecko_network = GECKO_NETWORK_MAP[network_key]
    base_url = f"https://api.geckoterminal.com/api/v2/networks/{gecko_network}/pools/{pool_address}"
    
    try:
        # We fetch the main pool data which contains volume
        headers = {"Accept": "application/json", "User-Agent": "DeFi-Dashboard/1.0"}
        
        # 1. Fetch Pool Details (Volume)
        pool_resp = requests.get(base_url, headers=headers, timeout=10)
        volume_24h = 0
        if pool_resp.status_code == 200:
            attrs = pool_resp.json().get("data", {}).get("attributes", {})
            # Handling different response structures from GeckoTerminal
            vol_usd = attrs.get("volume_usd", {})
            if isinstance(vol_usd, dict):
                volume_24h = float(vol_usd.get("h24", 0))
            else:
                volume_24h = float(vol_usd or 0)

        # 2. Fetch OHLCV (History)
        history_resp = requests.get(f"{base_url}/ohlcv/day?aggregate=1&limit=30", headers=headers, timeout=10)
        ohlcv_data = []
        if history_resp.status_code == 200:
            ohlcv_data = history_resp.json().get("data", {}).get("attributes", {}).get("ohlcv_list", [])
            
        return volume_24h, ohlcv_data

    except Exception:
        return 0, []

def process_pools_parallel(network_key, raw_pools):
    """
    Processes pools by fetching external data in parallel using ThreadPoolExecutor.
    This is significantly faster than a synchronous loop.
    """
    if not raw_pools:
        return []

    processed_data = []
    gecko_network = GECKO_NETWORK_MAP[network_key]

    # Prepare enriched data
    enriched_list = []
    for pool in raw_pools:
        # Calculate TVL: (liquidity * token0Price) * 2
        try:
            liquidity = float(pool.get('liquidity', 0))
            price0 = float(pool.get('token0Price', 0))
            tvl = (liquidity * price0) * 2 if price0 > 0 else 0
        except:
            tvl = 0

        enriched_list.append({
            "address": pool['id'],
            "token0": pool['token0']['symbol'],
            "token1": pool['token1']['symbol'],
            "tvl": tvl,
            "raw_volume": 0, # Placeholder
            "ohlcv": []      # Placeholder
        })

    # Use ThreadPoolExecutor for parallel fetching
    with st.spinner("Fetching real-time market data (GeckoTerminal)..."):
        with ThreadPoolExecutor(max_workers=10) as executor:
            # Create a future for each pool
            future_to_pool = {
                executor.submit(fetch_geckoterminal_data, network_key, p['address']): p
                for p in enriched_list
            }
            
            for future in as_completed(future_to_pool):
                pool_obj = future_to_pool[future]
                try:
                    vol, ohlcv = future.result()
                    pool_obj['raw_volume'] = vol
                    pool_obj['ohlcv'] = ohlcv
                except Exception:
                    pool_obj['raw_volume'] = 0
                    pool_obj['ohlcv'] = []

    # Calculate Metrics
    for p in enriched_list:
        # Utilization
        util = 0
        if p['tvl'] > 0:
            util = (p['raw_volume'] / p['tvl']) * 100
        
        # Sustainability
        trend = "Stable"
        sus_score = 0.0
        if p['ohlcv']:
            try:
                # OHLCV list format: [timestamp, open, high, low, close, volume]
                # Reverse to get chronological order (oldest -> newest) if needed, 
                # but GeckoTerminal usually returns newest first.
                # We need last 7 days vs prev 23 days.
                volumes = [float(x[5]) for x in p['ohlcv'] if len(x) >= 6]
                
                if len(volumes) >= 10:
                    recent_7 = volumes[:7]
                    prev_23 = volumes[7:30]
                    
                    if recent_7 and prev_23:
                        avg_7 = sum(recent_7) / len(recent_7)
                        avg_prev = sum(prev_23) / len(prev_23)
                        
                        if avg_prev > 0:
                            sus_score = ((avg_7 - avg_prev) / avg_prev) * 100
                            if sus_score > 0: trend = "Growing"
                            else: trend = "Shrinking"
            except:
                pass

        # IL Risk
        t0 = p['token0']
        t1 = p['token1']
        is_stable_0 = t0 in STABLECOINS
        is_stable_1 = t1 in STABLECOINS
        
        if is_stable_0 and is_stable_1:
            il_risk = "Low IL (Stable/Stable)"
            il_color = "🟢"
        elif is_stable_0 or is_stable_1:
            il_risk = "Medium IL"
            il_color = "🟡"
        else:
            il_risk = "Volatile Risk"
            il_color = "🔴"

        processed_data.append({
            "Pool Name": f"{t0}/{t1}",
            "Address": p['address'],
            "TVL": p['tvl'],
            "Volume 24h": p['raw_volume'],
            "Utilization": util,
            "Sustainability Score": sus_score,
            "Trend": trend,
            "IL Risk": il_risk,
            "IL Icon": il_color,
            "OHLCV": p['ohlcv']
        })
        
    return processed_data

# =============================================================================
# MAIN APP
# =============================================================================

def main():
    # --- SIDEBAR ---
    with st.sidebar:
        st.header("⚙️ Settings")
        network = st.selectbox("Network", ["Optimism (Velodrome)", "Base (Aerodrome)"])
        
        min_tvl = st.slider("Min TVL ($)", 100_000, 10_000_000, 250_000, step=50_000)
        min_util = st.slider("Min Utilization (%)", 0.0, 50.0, 0.0, step=0.5)
        
        st.markdown("---")
        st.caption("Data cached for 10 min.")

    # --- HEADER ---
    st.markdown('<h1 class="main-header">DeFi Efficiency Dashboard</h1>', unsafe_allow_html=True)
    st.caption(f"Monitoring high-efficiency pools on {network}")

    # --- DATA PIPELINE ---
    # 1. Fetch On-Chain State
    raw_pools = fetch_subgraph_pools(network)
    
    if not raw_pools:
        st.warning("No pools retrieved from Subgraph.")
        return

    # 2. Filter First (by TVL) before expensive API calls
    # We calculate a preliminary TVL just to filter the list efficiently
    eligible_pools = []
    for pool in raw_pools:
        try:
            tvl_est = (float(pool['liquidity']) * float(pool['token0Price'])) * 2
            if tvl_est >= min_tvl:
                eligible_pools.append(pool)
        except:
            continue

    # 3. Fetch Off-Chain Data & Process
    final_data = process_pools_parallel(network, eligible_pools)
    
    if not final_data:
        st.warning("No pools match criteria after fetching data.")
        return

    df = pd.DataFrame(final_data)
    
    # Post-Filtering (User sliders)
    df = df[df['Utilization'] >= min_util]
    df = df.sort_values(by="Utilization", ascending=False).reset_index(drop=True)

    # --- METRICS ---
    c1, c2, c3 = st.columns(3)
    total_tvl = df['TVL'].sum()
    avg_util = df['Utilization'].mean()
    growing_count = len(df[df['Trend'] == "Growing"])

    c1.metric("Total TVL", f"${total_tvl/1_000_000:.1f}M")
    c2.metric("Avg Utilization", f"{avg_util:.2f}%")
    c3.metric("Growing Pools", f"{growing_count}/{len(df)}")

    # --- MAIN TABLE ---
    st.markdown("### Pool Analysis")
    
    # Format for display
    display_df = df[["Pool Name", "TVL", "Volume 24h", "Utilization", "Trend", "IL Risk"]].copy()
    display_df["TVL"] = display_df["TVL"].apply(lambda x: f"${x/1_000_000:.2f}M")
    display_df["Volume 24h"] = display_df["Volume 24h"].apply(lambda x: f"${x/1_000_000:.2f}M" if x > 1_000_000 else f"${x/1_000:.0f}K")
    display_df["Utilization"] = display_df["Utilization"].apply(lambda x: f"{x:.2f}%")
    
    st.dataframe(display_df, use_container_width=True, height=400)

    # --- DETAIL VIEW ---
    st.markdown("### Volume Trends (30 Days)")
    selected_pool = st.selectbox("Select Pool", options=df["Pool Name"].tolist())
    
    if selected_pool:
        pool_data = df[df["Pool Name"] == selected_pool].iloc[0]
        ohlcv = pool_data['OHLCV']
        
        if ohlcv:
            # Parse OHLCV
            chart_rows = []
            for candle in ohlcv:
                # [timestamp, o, h, l, c, volume]
                try:
                    dt = datetime.fromtimestamp(int(candle[0]))
                    vol = float(candle[5])
                    chart_rows.append({"Date": dt, "Volume": vol})
                except:
                    pass
            
            chart_df = pd.DataFrame(chart_rows).sort_values("Date")
            
            fig = go.Figure()
            fig.add_trace(go.Scatter(
                x=chart_df['Date'], y=chart_df['Volume'],
                mode='lines+markers', fill='tozeroy', 
                line_color='#7c3aed', name='Daily Volume'
            ))
            
            fig.update_layout(
                template="plotly_dark",
                margin=dict(l=0, r=0, t=30, b=0),
                height=300
            )
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info("No chart data available for this pool.")

if __name__ == "__main__":
    main()