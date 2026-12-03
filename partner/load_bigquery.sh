#!/usr/bin/env bash
# Load partner metrics into BigQuery and create the privacy-safe views.
#   PROJECT=my-gcp-project ./partner/load_bigquery.sh partner/out/synthetic.ndjson
set -euo pipefail

PROJECT="${PROJECT:?Set PROJECT to your GCP project id}"
RAW="${RAW_DATASET:-billbuddy_raw}"
VIEWS="${VIEWS_DATASET:-billbuddy_partner}"
LOCATION="${LOCATION:-asia-south1}"
DATA="${1:-partner/out/synthetic.ndjson}"

bq --location="$LOCATION" mk --force --dataset "$PROJECT:$RAW"
bq --location="$LOCATION" mk --force --dataset "$PROJECT:$VIEWS"

bq --location="$LOCATION" load --replace --source_format=NEWLINE_DELIMITED_JSON \
  "$PROJECT:$RAW.daily_shop_metrics" "$DATA" partner/sql/schema.json

sed -e "s/\${RAW}/$PROJECT.$RAW/g" -e "s/\${VIEWS}/$PROJECT.$VIEWS/g" partner/sql/views.sql \
  | bq --location="$LOCATION" query --use_legacy_sql=false

echo "Done. Next: authorize the views on $RAW (see docs/gemini-enterprise.md) and give the agent only $VIEWS."
