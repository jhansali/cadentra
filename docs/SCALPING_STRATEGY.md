# Bidirectional scalping research

The strategy engine looks for five independent patterns in the existing Nasdaq-heavy basket. QQQ supplies cross-market context. Decision features are sampled on a one-second clock, and the default opportunity scan runs every five seconds. The execution model uses nanosecond trades and quotes.

| Rule | Signal | Direction |
|---|---|---|
| A · Passive spread capture | Spread and drift around microprice and rolling VWAP favor a passive order | Long or short |
| B · Short-term mean reversion | Price diverges from rolling VWAP and opposing pressure weakens during a weak trend | Long or short |
| C · Long pullback | Uptrend, recent dip, then recovery in price and order flow | Long |
| D · Short bounce | Downtrend, recent bounce, then selling pressure resumes | Short |
| E · Order-flow momentum | Aggressor-volume, quote imbalance, quote-based order flow and recent price movement align | Long or short |

A configurable classifier uses QQQ and stock returns, weighted moving-average slopes and crossovers, realized volatility, price relative to VWAP, relative strength and quote imbalance. Unstable or stale conditions suppress entry. Features use completed observations available by the decision clock. The relative-volume measure compares recent five-second activity with the trailing minute.

The strategy evaluates valid passive penny prices near the best bid and ask, midpoint, microprice and rolling VWAP. Explicit deterministic priors estimate fill odds, movement, recovery, stop and timeout odds, and holding time. The engine rejects insufficient expected net edge and ranks eligible opportunities by expected net return per dollar per unit time. The forecast interface can accommodate empirical models after more independent sessions are available.

Targets vary with fill price, spread, volatility, estimated movement and costs. Stops scale with volatility. Timeout, adverse QQQ moves, signal invalidation and session liquidation can also close positions. Pending entries and open positions share the $3,000 budget. The risk gate reserves size, fees and short collateral, limits symbol and subsector concentration, blocks new orders on loss or rejection thresholds and honors a kill switch. Subsector exposure is a coarse proxy for correlation. The configuration enables whole-share shorts for historical research with assumed availability. See the methodology for account and execution assumptions.
