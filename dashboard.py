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

st.markdown("""
<style>
    .stApp { background-color: #0e1117; }
    .main-header {
        font-size: 2.2rem; font-weight: 700; text-align: center;
        background: linear-gradient(90deg, #00d4ff, #7c3aed);
        -webkit-background-clip: text; -webkit-text-fill-color: transparent;
        margin-bottom: 1rem;
    }
    .metric-box {
        background-color: #1e293b; border: 1px solid #334155;
        border-radius: 10px; padding: 1rem; text-align: center;
    }
    footer {visibility: hidden;}
</style>
""", unsafe_allow_html=True)

# =============================================================================
# CONSTANTS & ENDPOINTS (UPDATED TO STUDIO URLs)
# =============================================================================

# Using Studio endpoints as the legacy Hosted Service is deprecated/unreliable
SUBGRAPH_ENDPOINTS = {
    "Velodrome (Optimism)": "https://api.studio.thegraph.com/query/64523/velodrome-v2/version/latest",
    "Aerodrome (Base)": "https://api.studio.thegraph.com/query/50527/aerodrome/version/latest",
    "Velodrome (Mode)": "https://api.studio.thegraph.com/query/64523/velodrome-mode/version/latest",
    "Velodrome (Fraxtal)": "https://api.studio.thegraph.com/query/64523/velodrome-frax/version/latest",
    "Velodrome (Scroll)": "https://api.studio.thegraph.com/query/64523/velodrome-scroll/version/latest",
}

GECKO_NETWORK_MAP = {
    "Velodrome (Optimism)": "optimism",
    "Aerodrome (Base)": "base",
    "Velodrome (Mode)": "mode",
    "Velodrome (Fraxtal)": "fraxtal",
    "Velodrome (Scroll)": "scroll",
}

GECKO_PROTOCOL_MAP = {
    "Velodrome (Optimism)": "velodrome-finance",
    "Aerodrome (Base)": "aerodrome-finance",
    "Velodrome (Mode)": "velodrome-finance",
    "Velodrome (Fraxtal)": "velodrome-finance",
    "Velodrome (Scroll)": "velodrome-finance",
}

STABLECOINS = ["USDC", "USDT", "DAI", "USDC.e", "DAI.e", "FRAX", "LUSD", "USDbC", "crvUSD", "sUSD", "FXS"]

GRAPHQL_QUERY = """
query GetTopPools($first: Int!) {
  pools(orderBy: liquidity, orderDirection: desc, first: $first) {
    id
    token0 { symbol }
    token1 { symbol }
    liquidity
    token0Price
  }
}
"""

# =============================================================================
# DATA FETCHING FUNCTIONS
# =============================================================================

@st.cache_data(ttl=600)
def fetch_pools_from_subgraph(network_key: str):
    """Fetch top 50 pools from Subgraph."""
    url = SUBGRAPH_ENDPOINTS[network_key]
    
    try:
        payload = {
            "query": GRAPHQL_QUERY,
            "variables": {"first": 50}
        }
        response = requests.post(url, json=payload, timeout=30)
        if response.status_code == 200:
            data = response.json()
            if "data" in data and "pools" in data["data"]:
                return data["data"]["pools"]
    except Exception as e:
        st.warning(f"Subgraph failed ({network_key}): {str(e)[:50]}...")
    return []

@st.cache_data(ttl=600)
def fetch_pools_from_gecko_fallback(network_key: str):
    """
    CRITICAL FALLBACK:
    If Subgraph is down, fetch the list of pools directly from GeckoTerminal.
    This ensures the app works even if The Graph is down.
    """
    gecko_net = GECKO_NETWORK_MAP[network_key]
    gecko_proto = GECKO_PROTOCOL_MAP[network_key]
    
    try:
        # GeckoTerminal endpoint for top pools by volume/TVL
        url = f"https://api.geckoterminal.com/api/v2/networks/{gecko_net}/dexes/{gecko_proto}/pools"
        params = {"page": 1} # Get first page (top pools)
        
        resp = requests.get(url, params=params, timeout=20)
        if resp.status_code == 200:
            data = resp.json()
            items = data.get("data", [])
            
            pools = []
            for item in items[:50]: # Limit to top 50
                attrs = item.get("attributes", {})
                name = attrs.get("name", "")
                # Parse "TokenA/TokenB" string
                tokens = name.split("/")
                t0 = tokens[0].strip() if len(tokens) > 0 else "?"
                t1 = tokens[1].strip() if len(tokens) > 1 else "?"
                
                pools.append({
                    "id": attrs.get("address", ""),
                    "token0": {"symbol": t0},
                    "token1": {"symbol": t1},
                    "liquidity": attrs.get("reserve_in_usd", 0), # Gecko calls reserve_in_usd roughly liquidity
                    "token0Price": 1.0, # Dummy price for fallback calculation
                    "is_fallback": True # Flag to know we came from here
                })
            return pools
    except Exception:
        pass
    return []

@st.cache_data(ttl=600)
def fetch_geckoterminal_data(network_key, pool_address):
    """Fetch Volume and OHLCV for a specific pool."""
    gecko_network = GECKO_NETWORK_MAP[network_key]
    base_url = f"https://api.geckoterminal.com/api/v2/networks/{gecko_network}/pools/{pool_address}"
    
    try:
        headers = {"Accept": "application/json"}
        # We need volume and history
        # To save requests, we can try to get history which often includes recent volume data in attributes
        # Or fetch separately.
        
        # 1. Get History
        h_resp = requests.get(f"{base_url}/ohlcv/day?aggregate=1&limit=30", headers=headers, timeout=10)
        ohlcv_data = []
        if h_resp.status_code == 200:
            ohlcv_data = h_resp.json().get("data", {}).get("attributes", {}).get("ohlcv_list", [])

        # 2. Get Pool Details (for 24h volume)
        p_resp = requests.get(base_url, headers=headers, timeout=10)
        vol_24h = 0
        if p_resp.status_code == 200:
            attrs = p_resp.json().get("data", {}).get("attributes", {})
            v_data = attrs.get("volume_usd", {})
            if isinstance(v_data, dict):
                vol_24h = float(v_data.get("h24", 0))
            else:
                vol_24h = float(v_data or 0)
        
        return vol_24h, ohlcv_data
    except:
        return 0, []

def process_pools_parallel(network_key, raw_pools):
    if not raw_pools: return []

    enriched_list = []
    
    # Pre-calculation
    for pool in raw_pools:
        try:
            liq = float(pool.get('liquidity', 0))
            price0 = float(pool.get('token0Price', 0))
            
            # If from Gecko fallback, 'liquidity' is actually already reserve_in_usd (TVL)
            if pool.get("is_fallback"):
                tvl = liq
            else:
                tvl = (liq * price0) * 2 if price0 > 0 else 0
            
        except:
            tvl = 0
            
        enriched_list.append({
            "address": pool['id'],
            "token0": pool['token0']['symbol'],
            "token1": pool['token1']['symbol'],
            "tvl": tvl,
            "raw_volume": 0,
            "ohlcv": []
        })

    # Parallel Fetch
    with st.spinner(f"Fetching real-time data for {len(enriched_list)} pools..."):
        with ThreadPoolExecutor(max_workers=10) as executor:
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
                except:
                    pass

    # Metrics Calculation
    final_data = []
    for p in enriched_list:
        util = (p['raw_volume'] / p['tvl']) * 100 if p['tvl'] > 0 else 0
        
        # Sustainability
        trend = "Stable"
        sus_score = 0
        if p['ohlcv']:
            try:
                volumes = [float(x[5]) for x in p['ohlcv'] if len(x) >= 6]
                if len(volumes) > 10:
                    recent_7 = sum(volumes[:7])/7
                    prev_23 = sum(volumes[7:30])/len(volumes[7:30]) if len(volumes[7:30]) > 0 else 0
                    if prev_23 > 0:
                        sus_score = ((recent_7 - prev_23) / prev_23) * 100
                        trend = "Growing" if sus_score > 0 else "Shrinking"
            except: pass

        # IL Risk
        t0, t1 = p['token0'], p['token1']
        is_stable = lambda s: s in STABLECOINS
        il = "Low IL (Stable/Stable)" if is_stable(t0) and is_stable(t1) else ("Medium IL" if is_stable(t0) or is_stable(t1) else "Volatile Risk")
        icon = "🟢" if "Low" in il else ("🟡" if "Medium" in il else "🔴")

        final_data.append({
            "Pool": f"{t0}/{t1}",
            "TVL": p['tvl'],
            "Vol 24h": p['raw_volume'],
            "Util %": util,
            "Trend": trend,
            "Score": sus_score,
            "IL Risk": f"{icon} {il}",
            "OHLCV": p['ohlcv'],
            "Address": p['address']
        })
        
    return final_data

# =============================================================================
# MAIN APP
# =============================================================================

def main():
    # --- SIDEBAR ---
    with st.sidebar:
        st.header("⚙️ Configuration")
        # Updated list to include all chains
        network = st.selectbox("Select Network", [
            "Velodrome (Optimism)", 
            "Aerodrome (Base)",
            "Velodrome (Mode)",
            "Velodrome (Fraxtal)",
            "Velodrome (Scroll)"
        ])
        
        min_tvl = st.slider("Min TVL ($)", 10_000, 10_000_000, 100_000, step=10_000, format="$%d")
        min_util = st.slider("Min Utilization (%)", 0.0, 100.0, 5.0, step=1.0)
        
        st.caption("Note: Data cached for 10 min.")

    # --- HEADER ---
    st.markdown('<h1 class="main-header">Velodrome/Aerodrome Analytics</h1>', unsafe_allow_html=True)
    st.caption(f"Tracking high-yield pools on {network}")

    # --- DATA PIPELINE ---
    
    # Step 1: Try Subgraph
    raw_pools = fetch_pools_from_subgraph(network)
    
    # Step 2: Fallback to GeckoTerminal if Subgraph returns empty
    if not raw_pools:
        st.info("🔄 Subgraph unreachable. Switching to GeckoTerminal API for pool list...")
        raw_pools = fetch_pools_from_gecko_fallback(network)

    if not raw_pools:
        st.error("❌ Unable to fetch data from any source.")
        st.write("Possible causes: API rate limits or maintenance.")
        return

    # Filter by TVL (pre-filter to save API calls)
    filtered_pools = []
    for p in raw_pools:
        try:
            # Approx TVL for filtering
            liq = float(p.get('liquidity', 0))
            price = float(p.get('token0Price', 0))
            est_tvl = (liq * price) * 2 if not p.get("is_fallback") else liq
            
            if est_tvl >= min_tvl:
                filtered_pools.append(p)
        except: continue

    # Process Data (Parallel Fetch)
    data = process_pools_parallel(network, filtered_pools)
    
    if not data:
        st.warning("No pools match your criteria.")
        return

    df = pd.DataFrame(data)
    
    # Post-Filter
    df = df[df['Util %'] >= min_util].reset_index(drop=True)

    # --- METRICS ---
    m1, m2, m3 = st.columns(3)
    total_tvl = df['TVL'].sum()
    avg_util = df['Util %'].mean()
    growing = len(df[df['Trend'] == "Growing"])

    m1.metric("Total TVL", f"${total_tvl/1_000_000:.1f}M")
    m2.metric("Avg Utilization", f"{avg_util:.1f}%")
    m3.metric("Growing Pools", f"{growing}/{len(df)}")

    # --- TABLE ---
    st.markdown("### Pool Leaderboard")
    
    disp = df[["Pool", "TVL", "Vol 24h", "Util %", "Trend", "IL Risk"]].copy()
    disp["TVL"] = (disp["TVL"] / 1_000_000).round(2).astype(str) + "M"
    disp["Vol 24h"] = (disp["Vol 24h"] / 1_000_000).round(2).astype(str) + "M"
    disp["Util %"] = disp["Util %"].round(2).astype(str) + "%"
    
    st.dataframe(disp, use_container_width=True, height=400)

    # --- CHARTS ---
    st.markdown("### Volume History (Top Pool)")
    if len(df) > 0:
        top_pool = df.iloc[0]
        ohlcv = top_pool['OHLCV']
        
        if ohlcv:
            rows = []
            for c in ohlcv:
                try:
                    rows.append({"Date": datetime.fromtimestamp(int(c[0])), "Vol": float(c[5])})
                except: pass
            
            chart_df = pd.DataFrame(rows).sort_values("Date")
            fig = px.line(chart_df, x="Date", y="Vol", title=f"30d Volume: {top_pool['Pool']}", template="plotly_dark")
            st.plotly_chart(fig, use_container_width=True)

if __name__ == "__main__":
    main()
