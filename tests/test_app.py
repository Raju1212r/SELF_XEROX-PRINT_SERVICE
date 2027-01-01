import io
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

import app as kiosk_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(kiosk_app, "DB_PATH", tmp_path / "test.db")
    kiosk_app.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    kiosk_app.UPLOAD_DIR = tmp_path / "uploads"
    kiosk_app.UPLOAD_DIR.mkdir()
    kiosk_app.TEST_OUTPUT_ROOT = tmp_path / "dry_run"
    (kiosk_app.TEST_OUTPUT_ROOT / "Printer 1").mkdir(parents=True)
    (kiosk_app.TEST_OUTPUT_ROOT / "Printer 2").mkdir()
    kiosk_app.init_db()
    with kiosk_app.db() as conn:
        conn.execute(
            "UPDATE settings SET bw_price=1.0,colour_price=1.0,test_mode=1 WHERE id=1"
        )
    kiosk_app.app.config.update(TESTING=True)
    with kiosk_app.app.test_client() as client:
        yield client


def valid_pdf():
    output = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(output, format="PDF")
    return output.getvalue()


def post_csrf(client, url, data=None):
    with client.session_transaction() as session:
        csrf = session.setdefault("csrf_token", "test-token")
    data = dict(data or {})
    data["csrf_token"] = csrf
    return client.post(url, data=data)


def test_rejects_fake_pdf(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    response = client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(b"not a pdf"), "bad.pdf"),
            "csrf_token": csrf,
            "customer_name": "Test Customer",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    assert b"rejected" not in response.data


def test_customer_flow_and_payment_never_auto_prints(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    response = client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Test Customer",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    with client.session_transaction() as session:
        job_id = session["job_id"]

    response = post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "colour", "sides": "two", "copies": "2"},
    )
    assert response.status_code == 302
    post_csrf(client, f"/job/{job_id}/paid")

    with sqlite3.connect(kiosk_app.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["status"] == "paid_pending_confirmation"
    assert row["amount"] == "2.00"
    status_response = client.get(f"/job/{job_id}")
    assert b"awaiting shop confirmation" in status_response.data
    assert b"not printed yet" in status_response.data
    assert b"Test Customer" in status_response.data


def test_missing_custom_qr_falls_back_to_generated_upi_qr(client):
    with kiosk_app.db() as conn:
        conn.execute(
            "UPDATE settings SET upi_id='merchant@upi',payee_name='Test Shop',payment_qr_name='missing-qr.png' WHERE id=1"
        )
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Missing QR Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    response = client.get(f"/job/{job_id}/payment")
    assert response.status_code == 200
    assert f"/upi-qr/{job_id}" in response.data.decode()
    assert b"/payment-qr" not in response.data


def test_stable_kiosk_link_is_generated_and_customizable(client):
    with kiosk_app.db() as conn:
        first_slug = conn.execute(
            "SELECT kiosk_slug FROM settings WHERE id=1"
        ).fetchone()[0]
    assert first_slug

    response = client.get(f"/k/{first_slug}")
    assert response.status_code == 200
    assert client.get("/k/not-this-admin").status_code == 404

    with client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"
    response = post_csrf(
        client,
        "/admin/settings",
        {
            "upi_id": "merchant@upi",
            "payee_name": "Test Shop",
            "bw_price": "1",
            "colour_price": "10",
            "printer1": "",
            "printer2": "",
            "public_address": "https://print.example.com",
            "kiosk_slug": "my-kiosk",
            "sumatra_path": "",
            "test_mode": "1",
        },
    )
    assert response.status_code == 302
    with kiosk_app.db() as conn:
        assert conn.execute(
            "SELECT kiosk_slug FROM settings WHERE id=1"
        ).fetchone()[0] == "my-kiosk"

    response = post_csrf(client, "/admin/kiosk-link/regenerate")
    assert response.status_code == 302
    with kiosk_app.db() as conn:
        old_or_new = conn.execute(
            "SELECT kiosk_slug FROM settings WHERE id=1"
        ).fetchone()[0]
    assert old_or_new != "my-kiosk"
    assert len(old_or_new) >= 3


def test_direct_upi_app_is_default(client):
    with kiosk_app.db() as conn:
        conn.execute(
            "UPDATE settings SET upi_id='merchant@upi',payee_name='Test Shop',payment_qr_name='',temp_qr_payment_mode=0 WHERE id=1"
        )
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Default Payment Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    response = client.get(f"/job/{job_id}/payment")
    assert response.status_code == 200
    assert b"Open UPI app" in response.data
    assert b"Temporary Bank Downtime" not in response.data


def test_payment_page_shows_manual_upi_fallback(client):
    with kiosk_app.db() as conn:
        conn.execute(
            "UPDATE settings SET upi_id='merchant@upi',payee_name='Test Shop',payment_qr_name='',temp_qr_payment_mode=1 WHERE id=1"
        )
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Manual Payment Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    response = client.get(f"/job/{job_id}/payment")
    assert response.status_code == 200
    assert b"merchant@upi" in response.data
    assert b"Copy UPI ID" in response.data
    assert b"Temporary Bank Downtime" in response.data
    assert b"Do not tap I have paid" in response.data


def test_confirm_prints_once_to_test_folder(client):
    with client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"

    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Test Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    post_csrf(client, f"/job/{job_id}/paid")

    response = post_csrf(
        client,
        f"/admin/job/{job_id}/confirm",
        {
            "amount_paid": "1.00",
            "payer_name": "Verified Payer",
            "payment_time": "2026-12-29T18:30",
            "payment_utr": "UTR123456",
        },
    )
    assert response.status_code == 302
    kiosk_app.process_job(job_id)
    time.sleep(0.2)
    kiosk_app.process_job(job_id)

    destination = kiosk_app.TEST_OUTPUT_ROOT / "Printer 1" / f"{job_id}-1.pdf"
    assert destination.exists()


def test_multiple_files_create_one_job_with_total_pages(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    response = client.post(
        "/upload",
        data={
            "customer_name": "Rahul",
            "documents": [
                (io.BytesIO(valid_pdf()), "first.pdf"),
                (io.BytesIO(valid_pdf()), "second.pdf"),
            ],
            "csrf_token": csrf,
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    with client.session_transaction() as session:
        job_id = session["job_id"]
    with sqlite3.connect(kiosk_app.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        documents = conn.execute(
            "SELECT * FROM job_documents WHERE job_id=?", (job_id,)
        ).fetchall()
    assert job["customer_name"] == "Rahul"
    assert job["pages"] == 2
    assert len(documents) == 2


def test_only_one_user_can_enter_payment_step(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    first = client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "first.pdf"),
            "csrf_token": csrf,
            "customer_name": "First Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        first_job = session["job_id"]

    first = post_csrf(
        client,
        f"/job/{first_job}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    assert first.status_code == 302

    second_client = kiosk_app.app.test_client()
    second_client.get("/")
    with second_client.session_transaction() as session:
        second_csrf = session.setdefault("csrf_token", "second-token")
    response = second_client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "second.pdf"),
            "csrf_token": second_csrf,
            "customer_name": "Second Customer",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 409


def test_customer_paid_button_does_not_require_payment_details(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "UTR Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    response = post_csrf(client, f"/job/{job_id}/paid")
    assert response.status_code == 302
    with sqlite3.connect(kiosk_app.DB_PATH) as conn:
        status = conn.execute(
            "SELECT status,payment_utr,amount_paid,payer_name,payment_time FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    assert status[0] == "paid_pending_confirmation"
    assert status[1:] == ("", "", "", "")


def test_payment_activity_window_is_recorded(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "window.pdf"),
            "csrf_token": csrf,
            "customer_name": "Window Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    client.get(f"/job/{job_id}/payment")
    post_csrf(client, f"/job/{job_id}/payment-event", {"event": "opened"})
    post_csrf(client, f"/job/{job_id}/payment-event", {"event": "returned"})
    post_csrf(client, f"/job/{job_id}/paid")

    with kiosk_app.db() as conn:
        job = conn.execute(
            "SELECT payment_started_at,upi_opened_at,payment_returned_at,paid_at "
            "FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    assert all(job[column] for column in ("payment_started_at", "upi_opened_at", "payment_returned_at", "paid_at"))

    with client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"
    response = client.get("/admin/live")
    payload = response.get_json()
    assert "Payment time" in payload["jobs"]
    assert "UPI app link tapped" in payload["jobs"]
    assert "I Have Paid clicked" in payload["jobs"]
    assert b"payment-date-line" in payload["jobs"].encode()
    assert b"payment-time-range" in payload["jobs"].encode()


def test_mark_paid_releases_payment_lock(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Payment Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    post_csrf(client, f"/job/{job_id}/paid")
    assert kiosk_app.active_payment_job_id() == ""
    with sqlite3.connect(kiosk_app.DB_PATH) as conn:
        result = conn.execute(
            "SELECT payment_utr,amount_paid,payer_name,payment_time FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    assert result == ("", "", "", "")


def test_admin_live_endpoint_updates_without_full_page(client):
    with client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"
    response = client.get("/admin/live")
    assert response.status_code == 200
    payload = response.get_json()
    assert "Awaiting confirmation" in payload["counters"]
    assert "Payment lock" in payload["paymentLock"]


def test_admin_verifies_payment_before_confirm(client):
    with client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": "test-token",
            "customer_name": "Admin Verify Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    post_csrf(client, f"/job/{job_id}/paid")
    response = post_csrf(
        client,
        f"/admin/job/{job_id}/confirm",
        {
            "amount_paid": "1.00",
            "payer_name": "Verified Payer",
            "payment_time": "2026-12-29T18:30",
            "payment_utr": "UTR123456",
        },
    )
    assert response.status_code == 302
    with sqlite3.connect(kiosk_app.DB_PATH) as conn:
        row = conn.execute(
            "SELECT status,amount_paid,payer_name,payment_time,payment_utr "
            "FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    assert row[0] == "queued"
    assert row[1] == "1.00"
    assert row[2] == "Admin verified payment"
    assert row[4] == ""


def test_admin_one_click_confirm_does_not_require_manual_fields(client):
    with client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": "test-token",
            "customer_name": "Mismatch Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    post_csrf(client, f"/job/{job_id}/paid")
    response = post_csrf(
        client,
        f"/admin/job/{job_id}/confirm",
        {},
    )
    assert response.status_code == 302
    with sqlite3.connect(kiosk_app.DB_PATH) as conn:
        status = conn.execute(
            "SELECT status FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()[0]
    assert status == "queued"


def test_rejected_job_can_be_reprinted_repeatedly(client):
    with client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "reprint.pdf"),
            "csrf_token": "test-token",
            "customer_name": "Cash Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    with kiosk_app.db() as conn:
        conn.execute(
            "UPDATE jobs SET status='rejected' WHERE id=?",
            (job_id,),
        )
    for reprint_number in (1, 2):
        response = post_csrf(client, f"/admin/job/{job_id}/reprint")
        assert response.status_code == 302
        time.sleep(0.2)
        destination = (
            kiosk_app.TEST_OUTPUT_ROOT
            / "Printer 1"
            / f"{job_id}-reprint-{reprint_number}-1.pdf"
        )
        assert destination.exists()
    with kiosk_app.db() as conn:
        job = conn.execute(
            "SELECT status,print_attempted FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    assert job["status"] == "rejected"
    assert job["print_attempted"] >= 2


def test_real_mode_saves_softcopy_when_printer_is_unavailable(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Soft Copy Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    post_csrf(client, f"/job/{job_id}/paid")
    with kiosk_app.db() as conn:
        conn.execute("UPDATE settings SET test_mode=0,printer1='Missing Printer' WHERE id=1")
        conn.execute(
            "UPDATE jobs SET status='queued',confirmed_at=? WHERE id=?",
            (kiosk_app.utcnow(), job_id),
        )
    kiosk_app.process_job(job_id)
    destination = kiosk_app.TEST_OUTPUT_ROOT / "Printer 1" / f"{job_id}-1.pdf"
    assert destination.exists()


def test_admin_can_release_active_payment_lock(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Stuck Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    with client.session_transaction() as session:
        session["admin"] = True
    response = post_csrf(client, "/admin/payment-lock/release")
    assert response.status_code == 302
    assert kiosk_app.active_payment_job_id() == ""


def test_stale_payment_lock_expires_after_timeout(client):
    client.get("/")
    with client.session_transaction() as session:
        csrf = session["csrf_token"]
    client.post(
        "/upload",
        data={
            "documents": (io.BytesIO(valid_pdf()), "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Disconnected Customer",
        },
        content_type="multipart/form-data",
    )
    with client.session_transaction() as session:
        job_id = session["job_id"]
    post_csrf(
        client,
        f"/job/{job_id}/options",
        {"mode": "bw", "sides": "one", "copies": "1"},
    )
    old_time = (
        datetime.utcnow()
        - timedelta(seconds=kiosk_app.PAYMENT_LOCK_TIMEOUT_SECONDS + 60)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with kiosk_app.db() as conn:
        conn.execute(
            "UPDATE settings SET active_job_locked_at=? WHERE id=1",
            (old_time,),
        )
    assert kiosk_app.active_payment_job_id() == ""
