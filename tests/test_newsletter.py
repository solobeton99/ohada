"""End-to-end regression tests for the newsletter system: auto-subscribe on
signup, homepage signup, duplicate protection, campaign creation/scheduling,
cron processing (send + delivery logging + duplicate-send prevention), and
unsubscribe (including that an unsubscribed address never receives mail).
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

_tmp_dir = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_tmp_dir, 'test_ohada_newsletter.db')}"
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


def _login_admin(client):
    return client.post("/login", data={"email": "admin@ohada.local", "password": "admin123"}, follow_redirects=True)


def _register(client, name, email, password="TestPass2026!"):
    return client.post(
        "/register",
        data={"name": name, "email": email, "password": password, "confirm_password": password, "plan": "Free"},
        follow_redirects=True,
    )


def test_new_registration_is_auto_subscribed(client):
    _register(client, "Newsletter Alice", "alice.newsletter@example.com")
    with app_module.app.app_context():
        sub = app_module.NewsletterSubscriber.query.filter_by(email="alice.newsletter@example.com").first()
        assert sub is not None
        assert sub.status == "subscribed"
        assert sub.source == "registration"
        assert sub.unsubscribe_token


def test_homepage_signup_creates_subscriber(client):
    resp = client.post("/newsletter/subscribe", data={"email": "bob.homepage@example.com"}, follow_redirects=True)
    assert resp.status_code == 200
    with app_module.app.app_context():
        sub = app_module.NewsletterSubscriber.query.filter_by(email="bob.homepage@example.com").first()
        assert sub is not None
        assert sub.status == "subscribed"
        assert sub.source == "homepage"


def test_homepage_signup_rejects_invalid_email(client):
    resp = client.post("/newsletter/subscribe", data={"email": "not-an-email"}, follow_redirects=True)
    assert resp.status_code == 200
    with app_module.app.app_context():
        assert app_module.NewsletterSubscriber.query.filter_by(email="not-an-email").first() is None


def test_duplicate_homepage_signup_does_not_create_second_row(client):
    client.post("/newsletter/subscribe", data={"email": "carol.dup@example.com"}, follow_redirects=True)
    client.post("/newsletter/subscribe", data={"email": "CAROL.DUP@example.com"}, follow_redirects=True)
    with app_module.app.app_context():
        count = app_module.NewsletterSubscriber.query.filter(
            app_module.db.func.lower(app_module.NewsletterSubscriber.email) == "carol.dup@example.com"
        ).count()
        assert count == 1


def test_unsubscribe_link_works_and_shows_confirmation(client):
    with app_module.app.app_context():
        sub, _, _ = app_module.subscribe_or_reactivate("dave.unsub@example.com")
        token = sub.unsubscribe_token

    resp = client.get(f"/newsletter/unsubscribe/{token}")
    assert resp.status_code == 200
    assert "désinscrit" in resp.get_data(as_text=True).lower()

    with app_module.app.app_context():
        sub = app_module.NewsletterSubscriber.query.filter_by(email="dave.unsub@example.com").first()
        assert sub.status == "unsubscribed"
        assert sub.unsubscribed_at is not None


def test_invalid_unsubscribe_token_shows_error_not_crash(client):
    resp = client.get("/newsletter/unsubscribe/not-a-real-token")
    assert resp.status_code == 404


def test_admin_can_create_and_schedule_and_send_campaign(client):
    _login_admin(client)

    # Two active subscribers, one already unsubscribed — must NOT receive it.
    with app_module.app.app_context():
        app_module.subscribe_or_reactivate("recipient1@example.com")
        app_module.subscribe_or_reactivate("recipient2@example.com")
        unsub, _, _ = app_module.subscribe_or_reactivate("optedout@example.com")
        unsub.status = "unsubscribed"
        unsub.unsubscribed_at = datetime.utcnow()
        app_module.db.session.commit()

    resp = client.post(
        "/admin/newsletter/campaigns/new",
        data={"subject": "Test Campaign", "content": "<p>Hello <strong>world</strong></p>"},
        follow_redirects=True,
    )
    assert resp.status_code == 200

    with app_module.app.app_context():
        campaign = app_module.Newsletter.query.filter_by(subject="Test Campaign").first()
        assert campaign is not None
        assert campaign.status == "draft"
        campaign_id = campaign.id

    # Preview must render without error.
    resp = client.get(f"/admin/newsletter/campaigns/{campaign_id}/preview")
    assert resp.status_code == 200
    assert "Hello" in resp.get_data(as_text=True)

    # Schedule it in the past so the cron sweep picks it up immediately.
    with app_module.app.app_context():
        campaign = app_module.Newsletter.query.get(campaign_id)
        campaign.status = "scheduled"
        campaign.scheduled_at = datetime.utcnow() - timedelta(minutes=1)
        app_module.db.session.commit()

    with app_module.app.app_context():
        summary = app_module.process_scheduled_newsletters()
        assert summary["processed_newsletters"] == 1

        campaign = app_module.Newsletter.query.get(campaign_id)
        assert campaign.status in {"sent", "failed"}
        assert campaign.sent_at is not None

        # A real send goes to every currently-subscribed address, not just
        # the two created in this test — other tests in this module create
        # their own subscribers first, so assert supersets, not exact counts.
        deliveries = app_module.NewsletterDelivery.query.filter_by(newsletter_id=campaign_id).all()
        delivered_emails = {d.subscriber.email for d in deliveries}
        assert {"recipient1@example.com", "recipient2@example.com"} <= delivered_emails
        assert "optedout@example.com" not in delivered_emails


def test_cron_run_twice_never_double_sends(client):
    _login_admin(client)
    with app_module.app.app_context():
        app_module.subscribe_or_reactivate("onlyonce@example.com")
        campaign = app_module.Newsletter(
            subject="No Double Send",
            content="<p>Once only</p>",
            status="scheduled",
            scheduled_at=datetime.utcnow() - timedelta(minutes=1),
        )
        app_module.db.session.add(campaign)
        app_module.db.session.commit()
        campaign_id = campaign.id

        app_module.process_scheduled_newsletters()
        first_deliveries = app_module.NewsletterDelivery.query.filter_by(newsletter_id=campaign_id).all()
        first_count = len(first_deliveries)
        assert first_count >= 1
        # The subscriber created in this test must have exactly one delivery row.
        assert sum(1 for d in first_deliveries if d.subscriber.email == "onlyonce@example.com") == 1

        # Newsletter is now "sent" (or "failed"), so a second sweep must be a no-op:
        # nothing left in "scheduled" status to claim.
        app_module.process_scheduled_newsletters()
        second_deliveries = app_module.NewsletterDelivery.query.filter_by(newsletter_id=campaign_id).all()
        assert len(second_deliveries) == first_count
        assert sum(1 for d in second_deliveries if d.subscriber.email == "onlyonce@example.com") == 1


def test_cron_endpoint_requires_secret(client):
    resp = client.get("/cron/newsletters")
    assert resp.status_code == 401

    os.environ["CRON_SECRET"] = "test-secret-value"
    try:
        resp = client.get("/cron/newsletters", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401
        resp = client.get("/cron/newsletters", headers={"Authorization": "Bearer test-secret-value"})
        assert resp.status_code == 200
    finally:
        del os.environ["CRON_SECRET"]


def test_admin_subscriber_management(client):
    _login_admin(client)

    resp = client.post("/admin/newsletter/subscribers/add", data={"email": "managed@example.com"}, follow_redirects=True)
    assert resp.status_code == 200
    with app_module.app.app_context():
        sub = app_module.NewsletterSubscriber.query.filter_by(email="managed@example.com").first()
        assert sub is not None and sub.status == "subscribed"
        sub_id = sub.id

    client.post(f"/admin/newsletter/subscribers/{sub_id}/unsubscribe", follow_redirects=True)
    with app_module.app.app_context():
        assert app_module.NewsletterSubscriber.query.get(sub_id).status == "unsubscribed"

    client.post(f"/admin/newsletter/subscribers/{sub_id}/resubscribe", follow_redirects=True)
    with app_module.app.app_context():
        assert app_module.NewsletterSubscriber.query.get(sub_id).status == "subscribed"

    resp = client.get("/admin/newsletter/subscribers?q=managed")
    assert b"managed@example.com" in resp.data

    resp = client.get("/admin/newsletter/subscribers/export.csv")
    assert resp.status_code == 200
    assert b"managed@example.com" in resp.data


def test_non_admin_cannot_reach_newsletter_admin_pages(client):
    client.post("/register", data={
        "name": "Regular User", "email": "regular.newsletter@example.com",
        "password": "TestPass2026!", "confirm_password": "TestPass2026!", "plan": "Free",
    }, follow_redirects=True)

    resp = client.get("/admin/newsletter/subscribers", follow_redirects=True)
    assert "Seuls les administrateurs" in resp.get_data(as_text=True)

    resp = client.get("/admin/cron-jobs", follow_redirects=True)
    assert "Seuls les administrateurs" in resp.get_data(as_text=True)
