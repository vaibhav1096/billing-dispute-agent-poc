# billing-dispute-agent-poc

Synthetic B2B Billing & Invoice Dispute Resolution Agent built with **Google ADK**, **Vertex AI (Gemini)**, **BigQuery**, **Model Armor**, **Cloud DLP**, **Secret Manager**, and **Cloud Run**.

> **Data Policy:** 100% synthetic data only. No real customer, financial, or proprietary data is stored or processed.

## Prerequisites
- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)
- Google Cloud SDK (`gcloud`, `bq`) authenticated keyless via ADC (`gcloud auth application-default login`)

## Quickstart
1. Copy the non-secret configuration template:
   ```bash
   cp .env.example .env
   ```
   Fill in your non-secret project settings (`GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `BQ_DATASET`, etc.). Never place secrets or API keys in `.env`; application secrets live exclusively in Google Cloud Secret Manager.
2. Sync dependencies:
   ```bash
   uv sync
   ```
3. Run tests:
   ```bash
   uv run pytest
   ```

