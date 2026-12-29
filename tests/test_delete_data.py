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
