import re
import sqlite3
from pathlib import Path

from flask import Flask, session
from jinja2 import ChoiceLoader, DictLoader

from extensions import csrf
from modules.lms_admin import lms_admin_bp, program_sharing
from services import storage as tenant_storage


def test_shared_legacy_asset_uses_the_source_storage(tmp_path, monkeypatch):
    monkeypatch.setattr("services.tenant_context.get_current_institute_id", lambda default=None: 3)
    provider = tenant_storage.LocalStorageProvider()
    provider.base_dir = str(tmp_path)
    legacy = tmp_path / "uploads" / "documents" / "ccba.pdf"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"Global IT handout")
    assert not provider.file_exists("documents/ccba.pdf")
    assert provider.download_shared_lms_asset("documents/ccba.pdf", 1) == b"Global IT handout"


def test_ccba_share_preview_copy_and_revoke(tmp_path, monkeypatch):
    def connect():
        conn = sqlite3.connect(tmp_path / "sharing.db")
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    conn.executescript("""
        CREATE TABLE institutes (id INTEGER, name TEXT, slug TEXT, status TEXT);
        INSERT INTO institutes VALUES (3, 'Sri Lakshmi E-Seva Kendra', 'slk', 'onboarding');
        CREATE TABLE courses (id INTEGER, institute_id INTEGER, is_active INTEGER, course_name TEXT);
        INSERT INTO courses VALUES (4, 1, 1, 'Global IT CCBA'), (7, 3, 1, 'SLK CCBA');
        CREATE TABLE lms_programs (
            id INTEGER PRIMARY KEY, course_id INTEGER, program_name TEXT, program_reference_name TEXT,
            slug TEXT, description TEXT, is_published INTEGER, is_active INTEGER, is_deleted INTEGER,
            institute_id INTEGER, created_by INTEGER, created_at TEXT, updated_at TEXT);
        INSERT INTO lms_programs (id, institute_id, program_name, is_active, is_deleted, is_published) VALUES
            (10, 1, 'CCBA', 1, 0, 1), (11, 1, 'Draft CCBA', 1, 0, 0), (12, 4, 'Other institute program', 1, 0, 1);
        CREATE TABLE lms_program_shares (
            id TEXT PRIMARY KEY, program_id INTEGER, recipient_institute_id INTEGER, allow_copy INTEGER,
            UNIQUE (program_id, recipient_institute_id));
        CREATE TABLE lms_master_chapters (
            id INTEGER PRIMARY KEY, title TEXT, description TEXT, status TEXT, institute_id INTEGER,
            is_shared INTEGER, created_by INTEGER, created_at TEXT, updated_at TEXT);
        INSERT INTO lms_master_chapters (id, title, status, institute_id) VALUES
            (20, 'CCBA Basics', 'active', 1), (21, 'Hidden chapter', 'active', 1),
            (22, 'Other institute chapter', 'active', 4);
        CREATE TABLE lms_program_chapters (
            id INTEGER PRIMARY KEY, program_id INTEGER, master_chapter_id INTEGER, chapter_order INTEGER,
            custom_title TEXT, is_visible INTEGER, created_at TEXT);
        INSERT INTO lms_program_chapters (program_id, master_chapter_id, chapter_order, is_visible) VALUES
            (10, 20, 1, 1), (10, 21, 2, 0), (10, 22, 3, 1);
        CREATE TABLE lms_master_topics (
            id INTEGER PRIMARY KEY, master_chapter_id INTEGER, title TEXT, short_description TEXT,
            topic_order INTEGER, status TEXT, institute_id INTEGER, is_shared INTEGER, created_at TEXT,
            updated_at TEXT);
        INSERT INTO lms_master_topics
            (id, master_chapter_id, title, topic_order, status, institute_id) VALUES
            (30, 20, 'Files and folders', 1, 'active', 1), (31, 20, 'Archived topic', 2, 'archived', 1);
        CREATE TABLE lms_topic_contents (
            id INTEGER PRIMARY KEY, topic_id INTEGER, master_topic_id INTEGER, content_title TEXT,
            content_mode TEXT, content_body TEXT, external_url TEXT, file_path TEXT, hotspots_json TEXT,
            display_order INTEGER, created_at TEXT, updated_at TEXT);
        INSERT INTO lms_topic_contents
            (id, master_topic_id, content_title, content_mode, content_body, file_path, display_order)
            VALUES (40, 30, 'CCBA lesson', 'rich_text', '<p>Lesson</p><script>alert(1)</script>',
                    'documents/handout.pdf', 1);
        CREATE TABLE lms_topic_attachments (
            id INTEGER PRIMARY KEY, topic_id INTEGER, master_topic_id INTEGER, attachment_type TEXT,
            file_name TEXT, file_size INTEGER, file_path TEXT, description TEXT, is_required INTEGER,
            uploaded_by INTEGER, created_at TEXT, updated_at TEXT);
        CREATE TABLE lms_assignments (
            id INTEGER PRIMARY KEY, master_topic_id INTEGER, title TEXT, description TEXT, file_path TEXT,
            original_filename TEXT, max_score INTEGER, passing_score INTEGER, completion_rule TEXT,
            allow_late_submission INTEGER, max_attempts INTEGER, is_required INTEGER, institute_id INTEGER,
            uploaded_by INTEGER, created_at TEXT, updated_at TEXT);
        INSERT INTO lms_assignments (master_topic_id,title,institute_id,max_score)
            VALUES (30,'Practice exercise',1,40), (30,'Foreign assignment',4,40);
        CREATE TABLE lms_program_resources (
            id INTEGER PRIMARY KEY, program_id INTEGER, resource_title TEXT, resource_type TEXT,
            file_path TEXT, is_active INTEGER, created_at TEXT, updated_at TEXT);
        CREATE TABLE lms_topics (id INTEGER, chapter_id INTEGER);
        CREATE TABLE lms_chapters (id INTEGER, program_id INTEGER);
    """)
    conn.close()

    class Storage:
        files = {"documents/handout.pdf": b"Handout"}

        def download_shared_lms_asset(self, path, source):
            assert source == 1
            return self.files[path]

        def upload_file(self, data, destination, **kwargs):
            self.files[destination] = data

    storage = Storage()
    monkeypatch.setattr(program_sharing, "get_conn", connect)
    monkeypatch.setattr(program_sharing, "get_current_institute_id", lambda: session.get("institute_id"))
    monkeypatch.setattr(program_sharing, "get_storage_service", lambda: storage)
    monkeypatch.setattr(program_sharing, "_ensure_master_bridge_topic", lambda *args: 100)
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
    app.config.update(TESTING=True, SECRET_KEY="sharing-test")
    app.jinja_loader = ChoiceLoader([DictLoader({"base.html": "{% block content %}{% endblock %}"}), app.jinja_loader])
    csrf.init_app(app)
    app.register_blueprint(lms_admin_bp)
    client = app.test_client()
    url = "/lms_admin/shared-programs"

    def identity(institute, role="admin"):
        with client.session_transaction() as state:
            state.update(institute_id=institute, user_id=50, role=role)

    def token_from(response):
        return re.search(r'name="csrf_token" value="([^"]+)"', response.text)[1]

    identity(1)
    outgoing = client.get(url)
    assert outgoing.status_code == 200
    assert "Draft CCBA" not in outgoing.text and "Other institute program" not in outgoing.text
    token = token_from(outgoing)
    assert client.post(f"{url}/10/access", data={"access": "read"}).status_code == 400
    assert client.post(f"{url}/10/access", data={"access": "read", "csrf_token": token}).status_code == 302
    conn = connect()
    share_id = conn.execute("SELECT id FROM lms_program_shares").fetchone()["id"]
    conn.close()
    shared_url = f"{url}/{share_id}"

    identity(4)
    assert client.get(shared_url).status_code == 404
    identity(3)
    page = client.get(shared_url)
    assert page.status_code == 200 and "Files and folders" in page.text and "Practice exercise" in page.text
    for excluded in ("Make editable copy", "Hidden chapter", "Other institute chapter", "Archived topic",
                     "Foreign assignment", "<script>", "documents/handout.pdf"):
        assert excluded not in page.text
    file_url = re.search(r'href="([^"]+/files/[a-f0-9]+)"', page.text)[1]
    assert client.get(file_url).data == b"Handout"
    intent = "a" * 32
    assert client.post(f"{shared_url}/copy", data={"csrf_token": token, "copy_request": intent}).status_code == 404
    assert client.get("/lms_admin/master/topic/30/edit").status_code == 404
    assert client.get("/lms_admin/content/40/edit").status_code == 404
    assert client.post(f"{url}/10/access", data={"access": "copy", "csrf_token": token}).status_code == 404

    identity(1)
    assert client.post(f"{url}/10/access", data={"access": "copy", "csrf_token": token}).status_code == 302
    identity(3)
    copy_page = client.get(shared_url)
    assert "Make editable copy" in copy_page.text
    intent = re.search(r'name="copy_request" value="([a-f0-9]+)"', copy_page.text)[1]
    assert client.post(f"{shared_url}/copy", data={"course_id": 4, "csrf_token": token, "copy_request": intent}).status_code == 400
    copy_form = {"course_id": 7, "csrf_token": token, "copy_request": intent}
    result = client.post(f"{shared_url}/copy", data=copy_form)
    assert result.status_code == 302 and result.location.endswith("/edit")
    assert client.post(f"{shared_url}/copy", data=copy_form).location == result.location
    conn = connect()
    draft = conn.execute("SELECT * FROM lms_programs WHERE institute_id = 3").fetchone()
    assert conn.execute("SELECT COUNT(*) FROM lms_programs WHERE institute_id = 3").fetchone()[0] == 1
    assert (draft["course_id"], draft["is_published"], draft["program_name"]) == (7, 0, "CCBA (Copy)")
    assignment = conn.execute("SELECT * FROM lms_assignments WHERE institute_id = 3").fetchone()
    assert assignment["max_score"] == 40 and assignment["master_topic_id"] != 30
    copy_path = conn.execute("SELECT file_path FROM lms_topic_contents WHERE id != 40").fetchone()[0]
    conn.close()
    assert copy_path.startswith("tenants/3/") and storage.files[copy_path] == b"Handout"

    identity(1)
    assert client.post(f"{url}/10/access", data={"access": "revoke", "csrf_token": token}).status_code == 302
    identity(3)
    assert client.get(shared_url).status_code == 404
    assert client.get(file_url).status_code == 404
