# The ₹25 Cr demo: channels, P&L, customers, reset

## The demo business (GlowBasket, built on first start, about 90 seconds)

| | Year to 29 Nov 2026 |
|---|---|
| Gross sales at MRP | ₹27.5 Cr |
| Net sales (after discounts, ex-GST) | ₹24.5 Cr |
| Net revenue (after returns) | ₹23.3 Cr |
| Orders | about 4.4 lakh (website 85k, rest reported by channels) |
| Products | 400 |
| EBITDA | −3.5% (a breakeven story) |

Channels (net revenue): Amazon ₹6.5 Cr, website ₹5.5 Cr, Nykaa ₹4.7 Cr, quick commerce ₹4.4 Cr, Flipkart ₹2.3 Cr.

- **Website**: one row per order, with customer IDs, warehouse dispatches and GA4-style web analytics. The warehouse,
  order-to-cash and stock checks look **only at website orders**, because marketplaces ship from their own warehouses.
- **Marketplaces and quick commerce**: one settlement line per product per day (units, price after the channel's
  discount, number of orders). There are no customer IDs and no dispatch rows. A product that is out of stock in our
  warehouse is not sold on the channels that day either.
- **Ad spend** (marketing/ad_spend_daily.csv): Meta and Google for the website, plus each marketplace's own ads and
  influencers. **Fixed costs** (finance/opex_monthly.csv): salaries, rent and warehouse, tech, agency and admin.
- **Planted**: from September, Flipkart ads were scaled up 2.4x and sales did not follow. The Revenue assurance agent
  raises it as "Flipkart loses money after fees and ads" (the return on ads fell from 9.4x to 4.1x).
- **Returning customers**: mostly recent and frequent buyers. About 11% of new customers order again the next month,
  and about 41% of website orders come from returning customers.

The tests use the smaller website-only data (a ₹2 Cr brand), so every planted number in them is unchanged.

## P&L (Business page, P&L tab; tools pnl_statement, pnl_summary, channel_economics)

Gross sales → discounts → returns → **net revenue** → COGS → **gross margin**
→ channel commission and fees, shipping, payment gateway and COD, packaging → **CM1**
→ marketing → **CM2** → fixed costs → **EBITDA**.

Columns can be by month or by channel. Fixed costs and EBITDA are shown for the whole business only, never split
across channels.

**Rates** (commission, shipping, gateway, packaging) are typical Indian rates and are an **assumption** until the
client's contracts are entered in the client setup:

```
[pnl.channels.amazon]
commission_pct = 14
fee_per_order = 25
shipping_per_order = 55
```

Data without ad spend or fixed costs stops at CM1.

## Customers and the website funnel (Business page, Customers and Website funnel tabs)

The tabs show:
- monthly active, new and returning customers;
- repeat order %;
- revenue from new and from returning customers;
- cohort retention after 1, 2, 3 and 6 months;
- the funnel: sessions → product views → add to cart → checkout → orders.

These are **website customers only**: marketplaces do not share who bought.

## Today

- The default tiles now include **EBITDA, last 28 days**. A tap on it opens the P&L.
- The story adds one sentence: "After all costs the business is losing 2.8% of sales; Flipkart loses money after
  fees and ads."
- Each person's own tile choice is kept.

## Reset demo (admins, built-in demo only)

**Agents and data → Schedule → Reset the demo**: tick the box, then press **Reset demo**. It takes about two minutes.

What it does:
- builds the data again;
- clears issues, actions, questions, agent runs and rule changes, locally and in Supabase;
- runs the agents once.

What it keeps: people, sign-ins, email directory, tiles and the schedule.

The first start after this update converts the old website-only demo in the same way, once.

The GitHub schedule builds the same demo data (₹25 Cr, through 29 Nov), so its runs match the app.

## Size and speed

- A full build takes about 90 seconds and needs about 800 MB of memory at peak (Streamlit Community Cloud allows up to
  about 2.7 GB).
- The database is about 140 MB.
