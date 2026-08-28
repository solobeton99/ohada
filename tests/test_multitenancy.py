"""Regression test for self-service registration tenant isolation.

Every new self-service signup (no invite token) must get its own Company
with its own SYSCOHADA chart of accounts — never the shared/first company
in the database. Two unrelated signups must never end up as members of the
same company or see each other's ledger data.
"""
import os
import sys
import tempfile

import pytest

_tmp_dir = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_tmp_dir, 'test_ohada_multitenancy.db')}"
os.environ["FLASK_DEBUG"] = "0"
for _var in ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME", "DB_PORT", "DB_DRIVER"):
    os.environ[_var] = ""

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402


@pytest.fixture()
def client():
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def _register(client, name, email, password="TestPass2026!", company_name=""):
    return client.post(
        "/register",
        data={
            "name": name,
            "email": email,
            "company_name": company_name,
            "password": password,
            "confirm_password": password,
            "plan": "Free",
        },
        follow_redirects=True,
    )


def test_self_service_signup_gets_its_own_isolated_company(client):
    with app_module.app.app_context():
        seeded_company = app_module.Company.query.first()
        seeded_company_id = seeded_company.id

    resp_a = _register(client, "Alice Owner", "alice.tenant.test@example.com")
    assert resp_a.status_code == 200

    with app_module.app.app_context():
        user_a = app_module.User.query.filter_by(email="alice.tenant.test@example.com").first()
        assert user_a is not None
        company_a_id = user_a.company_id
        # Must NOT land in the pre-existing seeded/demo company.
        assert company_a_id != seeded_company_id
        # The new company must have its own full SYSCOHADA chart of accounts.
        accounts_a = app_module.Account.query.filter_by(company_id=company_a_id).count()
        assert accounts_a == len(app_module.SYSCOHADA_DEFAULT_ACCOUNTS)

    client.get("/logout")

    resp_b = _register(client, "Bob Owner", "bob.tenant.test@example.com")
    assert resp_b.status_code == 200

    with app_module.app.app_context():
        user_b = app_module.User.query.filter_by(email="bob.tenant.test@example.com").first()
        assert user_b is not None
        company_b_id = user_b.company_id
        assert company_b_id != seeded_company_id
        # Two unrelated signups must never share a company.
        assert company_b_id != company_a_id

        # Each user's membership must point at their own company only.
        memberships_b = app_module.UserCompany.query.filter_by(user_id=user_b.id).all()
        assert [m.company_id for m in memberships_b] == [company_b_id]


def test_signup_with_explicit_company_name_is_respected(client):
    resp = _register(
        client,
        "Carol Owner",
        "carol.tenant.test@example.com",
        company_name="Carol Consulting SARL",
    )
    assert resp.status_code == 200

    with app_module.app.app_context():
        user_c = app_module.User.query.filter_by(email="carol.tenant.test@example.com").first()
        assert user_c is not None
        company_c = app_module.Company.query.get(user_c.company_id)
        assert company_c.name == "Carol Consulting SARL"


def test_signup_without_company_name_falls_back_to_default(client):
    resp = _register(client, "Dave Owner", "dave.tenant.test@example.com")
    assert resp.status_code == 200

    with app_module.app.app_context():
        user_d = app_module.User.query.filter_by(email="dave.tenant.test@example.com").first()
        assert user_d is not None
        company_d = app_module.Company.query.get(user_d.company_id)
        assert company_d.name == "Société de Dave Owner"


def test_self_service_signup_is_not_a_platform_admin(client):
    """Regression: self-service signups must never get access to /admin
    (site-wide SMTP/API credentials, pricing, payment links) just because
    their per-company `role` defaults to "admin" of their own company."""
    _register(client, "Frank Owner", "frank.tenant.test@example.com")

    with app_module.app.app_context():
        user_f = app_module.User.query.filter_by(email="frank.tenant.test@example.com").first()
        assert user_f is not None
        assert user_f.is_platform_admin is False

    resp = client.get("/admin/settings", follow_redirects=True)
    assert b"Seuls les administrateurs peuvent modifier les r\xc3\xa9glages du produit." in resp.data

    resp = client.get("/admin/users", follow_redirects=True)
    assert b"Seuls les administrateurs peuvent g\xc3\xa9rer les utilisateurs." in resp.data


def test_company_founder_becomes_its_admin(client):
    """Regression: creating an additional company (e.g. a Premium user with
    several companies) must make the creator its admin, not a plain member —
    otherwise they can't manage their own team/invites on that company."""
    _register(client, "Grace Owner", "grace.tenant.test@example.com")

    with app_module.app.app_context():
        user = app_module.User.query.filter_by(email="grace.tenant.test@example.com").first()
        # Give her enough headroom to add a second company for this test.
        premium = app_module.MembershipPlan.query.filter_by(name="Premium").first()
        user.membership_plan_id = premium.id if premium else user.membership_plan_id
        app_module.db.session.commit()

    resp = client.post(
        "/companies/add",
        data={"name": "Grace Second Co", "country": "CI", "currency": "XOF"},
        follow_redirects=True,
    )
    assert resp.status_code == 200

    with app_module.app.app_context():
        user = app_module.User.query.filter_by(email="grace.tenant.test@example.com").first()
        second_co = app_module.Company.query.filter_by(name="Grace Second Co").first()
        assert second_co is not None
        membership = app_module.UserCompany.query.filter_by(user_id=user.id, company_id=second_co.id).first()
        assert membership is not None
        assert membership.role == "admin"

    resp = client.get("/team", follow_redirects=True)
    assert b"Permission refus\xc3\xa9e" not in resp.data
