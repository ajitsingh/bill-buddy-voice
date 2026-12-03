-- Partner-facing views for the Bill Buddy Gemini Enterprise agent.
-- `${RAW}` holds the base table; `${VIEWS}` holds only these views and is the
-- only dataset the agent is given. Areas with fewer than 5 shops are dropped
-- here, so no answer can single out an individual shop.
-- Definitions must match partner/golden.py.

CREATE OR REPLACE VIEW `${VIEWS}.area_daily` AS
WITH eligible AS (
  SELECT area
  FROM `${RAW}.daily_shop_metrics`
  GROUP BY area
  HAVING COUNT(DISTINCT shop_id) >= 5
)
SELECT
  m.area,
  m.metric_date,
  COUNT(DISTINCT m.shop_id) AS shops,
  SUM(m.cash_sales + m.credit_given) AS total_sales,
  SUM(m.credit_given) AS credit_given,
  SUM(m.payments_received) AS payments_received,
  SUM(m.outstanding_credit) AS outstanding_credit,
  SUM(m.overdue_amount) AS overdue_amount,
  LOGICAL_OR(m.synthetic) AS includes_synthetic_data
FROM `${RAW}.daily_shop_metrics` AS m
JOIN eligible USING (area)
GROUP BY m.area, m.metric_date;

-- Last 28 days vs the 28 days before, per area.
CREATE OR REPLACE VIEW `${VIEWS}.area_4_week_comparison` AS
WITH bounds AS (
  SELECT MAX(metric_date) AS last_day FROM `${VIEWS}.area_daily`
),
periods AS (
  SELECT
    d.*,
    CASE
      WHEN d.metric_date > DATE_SUB(b.last_day, INTERVAL 28 DAY) THEN 'last'
      WHEN d.metric_date > DATE_SUB(b.last_day, INTERVAL 56 DAY) THEN 'previous'
    END AS period
  FROM `${VIEWS}.area_daily` AS d
  CROSS JOIN bounds AS b
)
SELECT
  area,
  SUM(IF(period = 'last', total_sales, 0)) AS sales_last_4_weeks,
  SUM(IF(period = 'previous', total_sales, 0)) AS sales_previous_4_weeks,
  ROUND(SAFE_DIVIDE(
    SUM(IF(period = 'last', total_sales, 0)) - SUM(IF(period = 'previous', total_sales, 0)),
    SUM(IF(period = 'previous', total_sales, 0))
  ) * 100, 1) AS sales_growth_pct,
  ROUND(SAFE_DIVIDE(SUM(IF(period = 'last', payments_received, 0)), SUM(IF(period = 'last', credit_given, 0))), 3)
    AS repayment_ratio_last_4_weeks,
  ROUND(SAFE_DIVIDE(SUM(IF(period = 'previous', payments_received, 0)), SUM(IF(period = 'previous', credit_given, 0))), 3)
    AS repayment_ratio_previous_4_weeks
FROM periods
WHERE period IS NOT NULL
GROUP BY area;

-- Credit health on the most recent day.
CREATE OR REPLACE VIEW `${VIEWS}.area_latest_health` AS
SELECT
  area,
  metric_date,
  shops,
  outstanding_credit,
  overdue_amount,
  ROUND(SAFE_DIVIDE(overdue_amount, outstanding_credit) * 100, 1) AS overdue_share_pct
FROM `${VIEWS}.area_daily`
WHERE metric_date = (SELECT MAX(metric_date) FROM `${VIEWS}.area_daily`);
