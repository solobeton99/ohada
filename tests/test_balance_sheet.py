"""Regression tests for the OHADA/SYSCOHADA balance sheet integrity invariant.

Total Actifs must always equal Total Passifs + Total Capitaux Propres (which
itself must include the current period's Résultat net). This must hold for
the seeded demo data and for any new data posted through the normal
double-entry journal entry flow, without any page-specific patching.

Run with: python3 -m pytest tests/test_balance_sheet.py -v
"""
import os
import sys
import tempfile

import pytest

# Use an isolated on-disk sqlite DB so this test never touches the real
# ohada_app.db (or a configured remote DB_HOST — see get_database_uri in
# app.py, which always prefers DATABASE_URL over DB_* vars for exactly this
# reason), and so create_app()'s seed_data() runs against a clean slate.
_tmp_dir = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_tmp_dir, 'test_ohada.db')}"
os.environ["FLASK_DEBUG"] = "0"
# Set (not delete) these so python-dotenv's load_dotenv(override=False) in
# app.py sees them as already-present and does NOT populate them from .env.
for _var in ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME", "DB_PORT", "DB_DRIVER"):
    os.environ[_var] = ""

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402


@pytest.fixture()
def client():
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def _login(client, email="demo@ohada.local", password="demo123"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=True)


def test_seeded_demo_data_balance_sheet_ties_out():
    with app_module.app.app_context():
        company = app_module.Company.query.first()
        assert company is not None
        balance_ok, delta = app_module.verify_balance_sheet(company.id)
        assert balance_ok, f"Balance sheet does not balance for seeded demo data: delta={delta}"


def test_reports_and_financial_statements_totals_agree():
    with app_module.app.app_context():
        company = app_module.Company.query.first()
        summary = app_module.get_summary_totals(company.id)
        statements = app_module.get_financial_statement_data(company.id)

        fs_total_assets = statements["balance_sheet"]["assets"][-1]["value"]
        fs_total_equity = statements["balance_sheet"]["equity"][-1]["value"]

        assert abs(summary["assets"] - fs_total_assets) <= 0.01
        assert abs(summary["equity"] - fs_total_equity) <= 0.01
        # Equity must include net income, not just the Capital ledger balance.
        assert summary["equity"] >= summary["net_result"]


def test_new_balanced_journal_entry_keeps_balance_sheet_tied(client):
    _login(client)
    with app_module.app.app_context():
        company = app_module.Company.query.first()
        journal = app_module.Journal.query.filter_by(company_id=company.id, code="GEN").first()
        bank = app_module.Account.query.filter_by(company_id=company.id, account_code="521").first()
        sales = app_module.Account.query.filter_by(company_id=company.id, account_code="701").first()
        journal_id, bank_id, sales_id = journal.id, bank.id, sales.id

    # Post a new sale settled directly to the bank account (521) — this is
    # exactly the scenario that used to break the balance sheet, because the
    # old code overrode the Bank account's balance with a separate
    # BankAccount.current_balance figure that this journal entry never touched.
    client.post(
        "/journal_entries",
        data={
            "journal_id": str(journal_id),
            "reference": "TEST-BANK-SALE",
            "description": "Vente réglée directement en banque",
            "account_id[]": [str(bank_id), str(sales_id)],
            "debit[]": ["500000", "0"],
            "credit[]": ["0", "500000"],
        },
        follow_redirects=True,
    )

    with app_module.app.app_context():
        company = app_module.Company.query.first()
        assert app_module.JournalEntry.query.filter_by(company_id=company.id, reference="TEST-BANK-SALE").first() is not None
        balance_ok, delta = app_module.verify_balance_sheet(company.id)
        assert balance_ok, f"Balance sheet broke after posting a balanced entry touching the Bank account: delta={delta}"


def test_financial_statements_page_shows_no_integrity_banner(client):
    _login(client)
    resp = client.get("/financial-statements")
    assert resp.status_code == 200
    assert "Contrôle d’intégrité" not in resp.get_data(as_text=True) and \
        "Contrôle d'intégrité" not in resp.get_data(as_text=True)


def test_reports_page_shows_no_integrity_banner(client):
    _login(client)
    resp = client.get("/reports")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "écart de bilan" not in text


def test_tafire_reconciles_for_vat_bearing_sale(client):
    """Regression: the TAFIRE (cash-flow reconciliation) used to ignore TVA
    à payer / TVA récupérable entirely, so any company with outstanding VAT
    — i.e. almost every real one — got a false "doesn't reconcile" banner
    even though the balance sheet itself ties out perfectly."""
    _login(client)
    with app_module.app.app_context():
        company = app_module.Company.query.first()
        journal = app_module.Journal.query.filter_by(company_id=company.id, code="GEN").first()
        receivables = app_module.Account.query.filter_by(company_id=company.id, account_code="411").first()
        sales = app_module.Account.query.filter_by(company_id=company.id, account_code="701").first()
        vat = app_module.Account.query.filter_by(company_id=company.id, account_code="4431").first()
        journal_id, receivables_id, sales_id, vat_id = journal.id, receivables.id, sales.id, vat.id

    client.post(
        "/journal_entries",
        data={
            "journal_id": str(journal_id),
            "reference": "TEST-VAT-SALE",
            "description": "Vente avec TVA collectée",
            "account_id[]": [str(receivables_id), str(sales_id), str(vat_id)],
            "debit[]": ["118000", "0", "0"],
            "credit[]": ["0", "100000", "18000"],
        },
        follow_redirects=True,
    )

    with app_module.app.app_context():
        company = app_module.Company.query.first()
        assert app_module.JournalEntry.query.filter_by(company_id=company.id, reference="TEST-VAT-SALE").first() is not None
        balance_ok, delta = app_module.verify_balance_sheet(company.id)
        assert balance_ok, f"Balance sheet broke after posting a VAT-bearing entry: delta={delta}"

        statements = app_module.get_financial_statement_data(company.id)
        tafire = statements["tafire"]
        assert tafire["reconciles"], (
            f"TAFIRE variation de trésorerie ({tafire['variation_tresorerie']}) "
            f"does not match trésorerie actuelle ({tafire['tresorerie_actuelle']})"
        )
