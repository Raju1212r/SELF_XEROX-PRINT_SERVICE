import io
import sqlite3

import pytest
from PIL import Image

import app as kiosk_app


@pytest.fixture
def delete_client(tmp_path, monkeypatch):
    monkeypatch.setattr(kiosk_app, "DB_PATH", tmp_path / "delete.db")
    kiosk_app.UPLOAD_DIR = tmp_path / "uploads"
    kiosk_app.UPLOAD_DIR.mkdir()
    kiosk_app.TEST_OUTPUT_ROOT = tmp_path / "dry_run"
    (kiosk_app.TEST_OUTPUT_ROOT / "Printer 1").mkdir(parents=True)
    (kiosk_app.TEST_OUTPUT_ROOT / "Printer 2").mkdir()
    kiosk_app.app.config.update(TESTING=True)
    kiosk_app.init_db()
    with kiosk_app.app.test_client() as client:
        yield client


def test_delete_job_removes_files_and_database_record(delete_client):
    pdf_bytes = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(pdf_bytes, format="PDF")
    pdf_bytes.seek(0)
    with delete_client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"
    delete_client.get("/")
    with delete_client.session_transaction() as session:
        csrf = session["csrf_token"]
    delete_client.post(
        "/upload",
        data={
            "documents": (pdf_bytes, "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Delete Customer",
        },
        content_type="multipart/form-data",
    )
    with delete_client.session_transaction() as session:
        job_id = session["job_id"]
    with kiosk_app.db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    stored_path = kiosk_app.UPLOAD_DIR / job["stored_name"]
    assert stored_path.exists()

    response = delete_client.post(
        f"/admin/job/{job_id}/delete",
        data={"csrf_token": "test-token"},
    )
    assert response.status_code == 302
    assert not stored_path.exists()
    with kiosk_app.db() as conn:
        assert conn.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM job_documents WHERE job_id=?",
            (job_id,),
        ).fetchone() is None


def test_delete_all_removes_every_job_and_customer_file(delete_client):
    with delete_client.session_transaction() as session:
        session["admin"] = True
        session["csrf_token"] = "test-token"

    pdf_bytes = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(pdf_bytes, format="PDF")
    pdf_bytes.seek(0)
    delete_client.get("/")
    with delete_client.session_transaction() as session:
        csrf = session["csrf_token"]
    delete_client.post(
        "/upload",
        data={
            "documents": (pdf_bytes, "document.pdf"),
            "csrf_token": csrf,
            "customer_name": "Bulk Delete Customer",
        },
        content_type="multipart/form-data",
    )

    qr_path = kiosk_app.UPLOAD_DIR / "payment-qr.png"
    qr_path.write_bytes(b"payment qr")
    with kiosk_app.db() as conn:
        conn.execute(
            "UPDATE settings SET payment_qr_name='payment-qr.png',active_job_id='TEST',active_job_locked_at='TEST' WHERE id=1"
        )
        job_count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    assert job_count >= 1

    softcopy = kiosk_app.TEST_OUTPUT_ROOT / "Printer 1" / "soft-copy.pdf"
    softcopy.write_bytes(b"soft copy")

    response = delete_client.post(
        "/admin/data/delete-all",
        data={"csrf_token": "test-token"},
    )
    assert response.status_code == 302
    with kiosk_app.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM job_documents").fetchone()[0] == 0
        s = conn.execute(
            "SELECT payment_qr_name,active_job_id FROM settings WHERE id=1"
        ).fetchone()
    assert s["payment_qr_name"] == "payment-qr.png"
    assert s["active_job_id"] == ""
    assert qr_path.exists()
    assert not softcopy.exists()
