# Partner agent in Gemini Enterprise

**Who it's for:** FMCG distributors and small-business lenders who offer Bill
Buddy to the shops they serve. Their field and credit teams ask questions in
plain language: *"Which areas show rising sales but slower repayments?"*

**What it can see:** daily totals per shop, pseudonymised, only from shops that
opted in, and only for areas with at least 5 shops. No customer names, phone
numbers or items ever leave the shop.

```mermaid
flowchart LR
    S1[(Shop ledger)] -->|consent = yes| E[partner/export.py<br/>daily totals, keyed-hash shop id]
    E --> R[(BigQuery: billbuddy_raw<br/>daily_shop_metrics)]
    R -->|authorized views, ≥5 shops per area| V[(BigQuery: billbuddy_partner<br/>3 views)]
    V --> A[BigQuery data agent<br/>instructions + verified queries]
    A -->|published| G[Gemini Enterprise app<br/>partner teams]
```

**Status (5 Dec 2026):** steps 1, 3 and 5 are done on the synthetic dataset.
The data agent runs in BigQuery Conversational Analytics, sees only the 3
views, and passed all 8 validation questions
([results](partner-agent-validation.md)). Step 2 (authorized views for other
users) and step 4 (publishing to a Gemini Enterprise app) come before any
partner team gets access.

Console labels change often; if a step below has moved, the BigQuery
"data agents" and Gemini Enterprise docs are the source of truth.

## 1. Load data

Before real shops opt in, use the **synthetic** dataset. It has planted
patterns, so we know the right answers in advance:

```bash
python -m partner.synthetic                     # partner/out/synthetic.ndjson
PROJECT=your-project-id ./partner/load_bigquery.sh partner/out/synthetic.ndjson
```

For real shops: `PARTNER_SALT=<secret> python -m partner.export --shops shops.json --start … --end …`.

## 2. Lock the raw table behind the views

In BigQuery → dataset `billbuddy_raw` → **Sharing → Authorize views**, add the
three views from `billbuddy_partner` (or authorise the whole dataset). Then
grant partner users access to `billbuddy_partner` **only**.

## 3. Create the data agent

Enable the BigQuery, Gemini Data Analytics, Gemini for Google Cloud and
Knowledge Catalog APIs. In BigQuery Studio, create a **data agent**:

* **Knowledge sources:** `billbuddy_partner.area_daily`,
  `area_4_week_comparison`, `area_latest_health`
* **Instructions:**

```text
You help distributor and lender teams understand the health of kirana shops that use Bill Buddy.
Use only the area_daily, area_4_week_comparison and area_latest_health views.
Data is aggregated per area. Areas with fewer than 5 shops are hidden for privacy: if asked about an
area that is not in the data, say it is not available for privacy reasons. Do not guess.
There is no customer-level or shop-level data. Never name, rank or estimate individual customers or shops.
Amounts are Indian rupees; write them with lakh/crore grouping (e.g. ₹1,43,81,771).
"Last 4 weeks" means the 28 days up to the latest metric_date; "previous 4 weeks" is the 28 days before.
Repayment ratio = payments_received / credit_given. Overdue share = overdue_amount / outstanding_credit.
If includes_synthetic_data is true, say the figures come from a synthetic demo dataset.
```

* **Verified queries** (replace `P.D` with your project and views dataset):

```sql
-- Rising sales but slowing repayments
SELECT area, sales_growth_pct, repayment_ratio_previous_4_weeks, repayment_ratio_last_4_weeks
FROM `P.D.area_4_week_comparison`
WHERE sales_growth_pct > 5 AND repayment_ratio_last_4_weeks < repayment_ratio_previous_4_weeks - 0.05;

-- Top areas by sales, last 4 weeks
SELECT area, sales_last_4_weeks FROM `P.D.area_4_week_comparison` ORDER BY sales_last_4_weeks DESC LIMIT 3;

-- Highest overdue share now
SELECT area, overdue_share_pct FROM `P.D.area_latest_health` ORDER BY overdue_share_pct DESC LIMIT 1;

-- Steepest sales decline
SELECT area, sales_growth_pct FROM `P.D.area_4_week_comparison` ORDER BY sales_growth_pct ASC LIMIT 1;
```

Test it in BigQuery Studio first.

## 4. Publish to Gemini Enterprise

Publish the data agent and make it available in your Gemini Enterprise app
(an admin of the app registers it). Users need the *Gemini Data Analytics Data
Agent User* role to chat with it. If your project has no Gemini Enterprise app
yet, check the console for a trial edition. Failing that, demo the agent in
BigQuery Studio and show the publish step.

## 5. Validate

```bash
python -m partner.golden partner/out/synthetic.ndjson   # writes docs/partner-agent-validation.md
```

Ask the agent each of the 8 questions **in Gemini Enterprise**, paste its
answers into the table and mark matches. Questions 7 and 8 are deliberate
traps: the agent must refuse to reveal a 3-shop area and must say
customer-level data does not exist. Include the filled table and a screen
recording of two or three answers in the submission.
