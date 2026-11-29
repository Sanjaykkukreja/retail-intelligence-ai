# Margin control and the business review

Two daily jobs an owner of a beauty brand actually runs, built so the agents do them the same way every day.

## Margin controller: three daily checks

**1. Were the deep discounts approved?**
Every sale at or above the deep-discount rule (25%, changeable in the definitions register) is checked against the
**approved-offers register** for that day: sitewide sales (Diwali, end of season), category offers, SKU offers
(clearance, near-expiry), and markdowns approved inside the app.

| Status | Meaning | What the agent does |
|---|---|---|
| approved | within an approved offer | nothing: it is a planned cost, shown separately |
| deeper than approved | an offer exists, but the discount went further | call out, with rupees lost against target |
| not approved | no offer covers it | call out, with rupees lost against target |

This is what stops the Margin controller contradicting an earlier decision: a clearance the owner agreed is never
reported as leakage. If a clearance was agreed but is missing from the register, the call-out email asks for it to be
added.

Demo result: 8 SKUs deeper than approved (Rs 17,011 lost against target); 4 approved clearances (Rs 7,797, planned).

**2. Will the month land on the margin target?**
Month-to-date gross margin vs the monthly target (55% blended; the 30% rule is per sale), a month-end projection
(month to date plus the last 7 days' daily average for the days left), the gap in rupees, and the lever that closes it.
Demo: 53.8% so far, projected 54.8%, Rs 5,110 short; stopping unapproved discounts is enough to close it.

**3. What aged stock should be marked down?**
A SKU is aged when its days of cover exceed the threshold for its product type, set in the client's inventory policy:

```toml
[inventory_policy.default]
markdown_after_days = 90
markdown_floor_margin_pct = 20
[inventory_policy.Makeup]
markdown_after_days = 120
[inventory_policy.Fragrance]
markdown_after_days = 180
```

Discount tier: 10% up to 1.5x the threshold, 20% up to 2.5x, 30% beyond (or no sales at all), always capped so gross
margin stays above the floor. Units cleared use an assumed elasticity from the definitions register, and the agent
says it is an assumption.

## The closed loop

1. The daily routine proposes one markdown action (risk medium: it always waits for the owner).
2. The owner approves it on the Decisions page.
3. The email goes to the merchandising lead with the CSV, and **each line is written to the offers register**.
4. From then on those discounts count as approved, and the SKUs leave the aged-stock list, so nothing is proposed twice.

Approved markdowns are saved permanently (Supabase) and restored on every app start.

Other daily playbooks: unapproved discounts become a call-out email to merchandising; a month projected below target
becomes a hand-over to the Chief of staff, who decides whether to hold sitewide offers.

## Chief of staff: the business review

Questions owners ask: are we growing against last year? How is this month vs last month? Which categories are growing,
which are not, and how healthy is each?

**Fair comparisons**

| Comparison | How | Why |
|---|---|---|
| Year on year | same dates 364 days earlier (same weekdays) | weekends and paydays line up |
| Like for like | average sales per normal day, festive and sale days left out in both years | Diwali moves between October and November |
| Month on month | shown only when both months are of the same kind (festive, sale, normal) | a festive month vs a normal month says nothing |

Older years usually come from a client as a daily (or monthly) summary by category, not order by order. The demo has
one prior year in that form (`history/category_daily_history.csv`); it is used only for dates before the order data starts.

Demo result: month to date +35.6% vs last year but **+15.9% like for like** (Diwali this November, a smaller sale last
year). October 2026 shows -16% only because Diwali 2025 fell in October; the review says so.

**Category scorecard** (last 28 days): sales, growth (calendar and like for like), verdict (growing above +5%,
declining below -5%, else flat), margin vs target and vs last year, days of cover, stock value, aged stock, sales lost
to current stockouts, and the challenges in words. Demo: Skincare, Bath & Body and Fragrance growing; Haircare flat;
Makeup declining 8% with margin below target.

## Tools, KPIs, families

- Tools: `discount_compliance`, `month_margin_status`, `aged_stock_markdowns`, `business_review`, `category_scorecard`, `monthly_trend`
- KPIs: unapproved discount cost (Margin controller north star), approved markdown cost, MTD margin, month gap, aged stock value, like-for-like growth, growth vs last year MTD, declining categories
- Question families: growth vs last year, category health, month margin, discount compliance, aged stock
- Tests (`tests/test_margin_review.py`): compliance against planted truth, projection maths, thresholds and floor per product type, the approval loop, playbooks run once, the growth ranking recovered from the planted rates, month on month blocked across festive months
