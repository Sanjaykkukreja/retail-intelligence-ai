# Trust layer: data health, agreed KPI definitions, Decide this week

Adopted from current retail AI practice (Nov 2026):
- data observability for agent pipelines;
- a governed semantic layer (Snowflake Business Ontology, 3 Nov 2026);
- weekly ranked decisions with profit and cash effect (Profitmind's model).

## 1. Data health (Agents and data → Data health; banner on Today and Business)

Every data load checks each feed:
- the billing file per channel: website, Amazon, Nykaa, Flipkart, quick commerce;
- refunds;
- warehouse stock counts, dispatches and receipts;
- GA4 sessions, product views and purchases;
- tickets, purchase orders, ad spend, fixed costs, approved offers and last year's history.

| Status | Rule |
|---|---|
| Up to date | data reaches the latest day |
| Late | 1–2 days behind the latest data (marketplace settlements often are) |
| Stale | 3+ days behind |
| Thin | the last day has under half the usual rows (partial file); not checked for lumpy feeds (refunds, tickets) |
| Columns changed | columns added or removed since the last load |
| Not connected | an optional source is missing; says what it would unlock |

- **Agents:** they receive the warnings in their context and must say when an answer uses a late feed.
- **Flipkart loss check:** a late channel is judged on its own last 28 days of data. A late settlement no longer makes
  Flipkart's loss look bigger than it is.
- **Planted in the demo:** the Flipkart settlement arrives 2 days late, so its data runs to 27 Nov.
- **Extension fix:** refunds now also keep arriving on the six extra days.

## 2. One agreed definition per KPI (Agents and data → Definitions → KPIs)

- **One list:** every KPI on the Business page (about 60) has a plain-English definition and an owner agent, in
  `retail_intel/metrics/scorecard.py`. The page, the tiles and the agents read the same list.
- **Sign-off:** one KPI at a time, or a whole group at once ("Sign off all KPIs in Profit"). Do it with the
  client's finance head at the pilot kick-off.
- **Changed definitions:** changing a definition voids its sign-off ("definition changed since") until it is agreed
  again.
- **Business page:** a "Definition agreed" column, and a "Show definitions" switch.
- **Agents:** the `kpi_scorecard` tool gives values, definitions and agreement status. The rule is to quote a KPI by
  its agreed definition and to say so when it is not agreed yet.

## 3. Decide this week (Today; the issue page; tool decide_this_week)

Every open issue becomes one decision, with its effect over the next 30 days on **profit** and on **cash**. The list
is ranked by profit. Negative cash means the decision uses cash, for example stock to buy.

| Issue | Profit | Cash | Assumption |
|---|---|---|---|
| Stuck paid orders | value × 30% × gross margin | value × 30% | 30% of customers cancel if nothing is done |
| Shipped, not invoiced | value × gross margin | value | – |
| Channel losing money | 28-day loss × 30/28 | same | ads back to break-even |
| Unapproved discounts | margin lost last sale | same | it would repeat |
| Stockout, PO on time | daily sales × days saved (≤ 7) × gross margin | 0, or extra units at cost when the PO covers < 30 days | a part shipment or an earlier slot saves up to 7 days |
| Stockout, PO late | daily sales × 7 × gross margin | same | chasing brings it 7 days sooner |
| Stockout, nothing on order | daily sales × days saved (≤ 14, ≤ lead time) × gross margin | −30 days of stock at cost | ordering today instead of at the next review |
| Runs out before stock could land | sales in the gap × gross margin | −draft POs at cost | – |
| Late purchase orders | lost sales/day × 7 × gross margin | 0 | chasing brings stock 7 days sooner |
| Aged stock markdown | about 0 | cash released at cost | margin floor kept |

- Each row shows "How it is sized".
- The issue page shows the same effect at the top.
- Results are judged on the check date (Actions taken).
- **Demo ranking after a reset:**
  1. Restock Niacinamide Moisturizer (+₹4.1 L profit, −₹7.1 L cash)
  2. Order the 156 products that run out before stock could land (+₹3.8 L, −₹12.2 L)
  3. Cut Flipkart ads (+₹3.0 L, +₹3.0 L)
  4. Restock Almond Face Wash
  5. Invoice the 132 unbilled orders

  Stuck orders rank 6th on profit although they are marked critical: the 30% cancellation assumption is
  conservative, and the reputational cost is not counted.

## Stockouts look at what is already on order

Before saying "order", a stockout decision reads the open purchase orders for that product: the supplier, the due date, whether it is late, and how many days of sales it covers. A supplier marked `supply = "own_plant"` in the vendor directory gets "schedule a production run" instead.

## Also fixed

**Reset demo** (and the one-time upgrade to the ₹25 Cr demo) cleared the agents' recommendations, so only the work
lists showed until the next data load. It now raises them again from the day's findings.
