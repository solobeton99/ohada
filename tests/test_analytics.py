"""Tests for the ledger-native analytics view and the LLM-backed Q&A
fallback behavior."""
import os
import sys
import tempfile

import pandas as pd
import pytest

_tmp_dir = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(_tmp_dir, 'test_ohada_analytics.db')}")
os.environ.setdefault("FLASK_DEBUG", "0")
# Set (not delete) these so python-dotenv's load_dotenv(override=False) in
# app.py sees them as already-present and does NOT populate them from .env,
# which would otherwise point the app at a real configured DB_HOST.
for _var in ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME", "DB_PORT", "DB_DRIVER"):
    os.environ.setdefault(_var, "")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402


@pytest.fixture()
def client():
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def _login(client, email="demo@ohada.local", password="demo123"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=True)


def test_ledger_analytics_reflects_seeded_ledger():
    with app_module.app.app_context():
        company = app_module.Company.query.first()
        data = app_module.get_ledger_analytics(company.id)

        assert set(data) >= {
            "monthly", "top_clients_receivables", "cash_total",
            "revenue", "expenses", "net_result",
            "avg_monthly_expense", "cash_runway_months",
        }
        assert len(data["monthly"]["labels"]) == 12
        assert len(data["monthly"]["revenue"]) == 12
        assert data["revenue"] >= 0
        # Seeded demo data has no unpaid invoices, so no receivables.
        assert data["top_clients_receivables"] == []


def test_monthly_series_matches_chart_api(client):
    _login(client)
    with app_module.app.app_context():
        company = app_module.Company.query.first()
        direct = app_module.get_monthly_revenue_expense_series(company.id)

    resp = client.get("/api/charts/revenue")
    assert resp.status_code == 200
    api_data = resp.get_json()
    assert api_data["labels"] == direct["labels"]
    assert api_data["revenue"] == direct["revenue"]


def test_answer_question_falls_back_without_api_key():
    df = pd.DataFrame({"revenue": [100.0, 200.0, 300.0], "customer": ["A", "B", "A"]})
    analysis = {"profile": {"quality_issues": []}, "kpis": [], "insights": ["fallback insight"]}
    result = app_module._answer_question("Quel est le revenu ?", analysis, df, api_key="", model="")
    assert result["source"] == "heuristique"
    assert result["answer"]


def test_answer_question_falls_back_on_bad_api_key():
    df = pd.DataFrame({"revenue": [100.0, 200.0, 300.0], "customer": ["A", "B", "A"]})
    analysis = {"profile": {"quality_issues": []}, "kpis": [], "insights": ["fallback insight"]}
    # An invalid key must never crash the request — it should degrade to
    # the deterministic heuristic instead.
    result = app_module._answer_question(
        "Quel est le client le plus important ?", analysis, df,
        api_key="sk-invalid-test-key", model="gpt-4o-mini",
    )
    assert result["source"] == "heuristique"
    assert "Alice" not in result["answer"] or "important" in result["answer"].lower()


def test_analytics_page_loads_with_ledger_section(client):
    _login(client)
    resp = client.get("/analytics")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "Analyse comptable" in text
    assert "ledgerTrendChart" in text
