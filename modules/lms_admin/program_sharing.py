"""Explicit curriculum sharing for Global IT's Sri Lakshmi pilot."""

import hashlib
import hmac
import mimetypes
import re
from datetime import datetime
from io import BytesIO
from urllib.parse import urlsplit
from uuid import uuid4

from flask import abort, current_app, flash, redirect, render_template, request, send_file, session, url_for
from werkzeug.utils import secure_filename

from db import get_conn
from modules.core.utils import admin_required, lms_content_manager_required
from services.storage import get_storage_service, map_local_path_to_gcs_path, parse_tenant_storage_path
from services.tenant_context import get_current_institute_id

from . import lms_admin_bp
from .routes import _ensure_master_bridge_topic, sanitize_rich_text


SOURCE_INSTITUTE = 1
RECIPIENT_INSTITUTE = 3
RECIPIENT_SLUG = "slk"
_SHAREABLE_PROGRAM = """
    p.institute_id = ? AND p.is_active = 1 AND p.is_deleted = 0
    AND p.is_published = 1
"""

_OWNED_MASTER_TOPIC = """SELECT mt.id FROM lms_master_topics mt
    JOIN lms_master_chapters mc ON mc.id = mt.master_chapter_id AND mc.institute_id = mt.institute_id
    WHERE mt.id = ? AND mt.institute_id = ?"""
_CURRICULUM_OWNERSHIP = {
    "program_id": "SELECT id FROM lms_programs WHERE id = ? AND institute_id = ?",
    "master_chapter_id": "SELECT id FROM lms_master_chapters WHERE id = ? AND institute_id = ?",
    "master_topic_id": _OWNED_MASTER_TOPIC,
    "chapter_id": """SELECT c.id FROM lms_chapters c JOIN lms_programs p ON p.id = c.program_id
                     WHERE c.id = ? AND p.institute_id = ?""",
    "topic_id": """SELECT t.id FROM lms_topics t JOIN lms_chapters c ON c.id = t.chapter_id
                   JOIN lms_programs p ON p.id = c.program_id WHERE t.id = ? AND p.institute_id = ?""",
    "assignment_id": """SELECT a.id FROM lms_assignments a JOIN lms_master_topics t ON t.id = a.master_topic_id
                       AND t.institute_id = a.institute_id WHERE a.id = ? AND a.institute_id = ?""",
    "resource_id": """SELECT r.id FROM lms_program_resources r JOIN lms_programs p ON p.id = r.program_id
                      WHERE r.id = ? AND p.institute_id = ?""",
}
for argument, table in (("content_id", "lms_topic_contents"), ("attachment_id", "lms_topic_attachments")):
    _CURRICULUM_OWNERSHIP[argument] = f"""
        SELECT item.id FROM {table} item
        LEFT JOIN lms_master_topics mt ON mt.id = item.master_topic_id
        LEFT JOIN lms_master_chapters mc ON mc.id = mt.master_chapter_id AND mc.institute_id = mt.institute_id
        LEFT JOIN lms_topics t ON t.id = item.topic_id
        LEFT JOIN lms_chapters c ON c.id = t.chapter_id
        LEFT JOIN lms_programs p ON p.id = c.program_id
        WHERE item.id = ? AND
          CASE WHEN item.master_topic_id IS NULL THEN p.institute_id ELSE mc.institute_id END = ?
    """


@lms_admin_bp.before_request
def require_owned_curriculum():
    """Shared access is granted through shared routes, never through source edit URLs."""
    ids = _CURRICULUM_OWNERSHIP.keys() & (request.view_args or {}).keys()
    if not ids or "user_id" not in session:
        return
    institute_id = get_current_institute_id()
    if institute_id is None or session.get("institute_id") != institute_id:
        abort(404)
    conn = get_conn()
    try:
        for argument in ids:
            query = _CURRICULUM_OWNERSHIP[argument]
            if argument == "chapter_id" and request.endpoint == "lms_admin.list_program_chapter_topics":
                query = _CURRICULUM_OWNERSHIP["master_chapter_id"]
            item_id = request.view_args[argument]
            if conn.execute(query, (item_id, institute_id)).fetchone():
                continue
            # A deleted lesson can still have history belonging to this institute.
            if request.endpoint == "lms_admin.content_history" and conn.execute(
                """SELECT r.id FROM lms_content_revisions r
                   JOIN lms_master_topics mt ON mt.id = r.master_topic_id
                   JOIN lms_master_chapters mc ON mc.id = mt.master_chapter_id
                     AND mc.institute_id = mt.institute_id
                   WHERE r.content_id = ? AND mt.institute_id = ?
                     AND NOT EXISTS (SELECT 1 FROM lms_topic_contents WHERE id = r.content_id)
                   LIMIT 1""",
                (item_id, institute_id),
            ).fetchone():
                continue
            abort(404)
    finally:
        conn.close()


def _staff_institute():
    institute_id = get_current_institute_id()
    if institute_id not in (SOURCE_INSTITUTE, RECIPIENT_INSTITUTE) or session.get("institute_id") != institute_id:
        abort(404)
    return institute_id


def _recipient(conn):
    return conn.execute(
        "SELECT name FROM institutes WHERE id = ? AND slug = ? AND status IN ('active', 'onboarding')",
        (RECIPIENT_INSTITUTE, RECIPIENT_SLUG),
    ).fetchone()


def _get_share(conn, share_id):
    if _staff_institute() != RECIPIENT_INSTITUTE or not _recipient(conn):
        abort(404)
    share = conn.execute(
        f"""SELECT p.id, p.program_name, p.description, s.allow_copy
            FROM lms_program_shares s JOIN lms_programs p ON p.id = s.program_id
            WHERE s.id = ? AND s.recipient_institute_id = ? AND {_SHAREABLE_PROGRAM}""",
        (share_id, RECIPIENT_INSTITUTE, SOURCE_INSTITUTE),
    ).fetchone()
    if not share:
        abort(404)
    return share


def _curriculum(conn, program_id):
    chapters = conn.execute(
        """SELECT c.id, c.title, c.description, link.custom_title, link.chapter_order
           FROM lms_program_chapters link
           JOIN lms_master_chapters c ON c.id = link.master_chapter_id
           WHERE link.program_id = ? AND link.is_visible = 1 AND c.institute_id = ?
             AND c.status = 'active'
           ORDER BY link.chapter_order, link.id""",
        (program_id, SOURCE_INSTITUTE),
    ).fetchall()
    result = []
    for chapter in chapters:
        chapter = dict(chapter)
        topics = conn.execute(
            """SELECT id, title, short_description, topic_order FROM lms_master_topics
               WHERE master_chapter_id = ? AND institute_id = ? AND status = 'active'
               ORDER BY topic_order, id""",
            (chapter["id"], SOURCE_INSTITUTE),
        ).fetchall()
        chapter["topics"] = []
        for topic in topics:
            topic = dict(topic)
            for key, query in (
                ("lessons", """SELECT content_title, content_mode, content_body, external_url,
                                      file_path, hotspots_json, display_order
                               FROM lms_topic_contents WHERE master_topic_id = ? ORDER BY display_order, id"""),
                ("attachments", """SELECT attachment_type, file_name, file_size, file_path, description, is_required
                                   FROM lms_topic_attachments WHERE master_topic_id = ? ORDER BY id"""),
                ("assignments", """SELECT title, description, file_path, original_filename, max_score,
                                          passing_score, completion_rule, allow_late_submission, max_attempts, is_required
                                   FROM lms_assignments WHERE master_topic_id = ? AND institute_id = ? ORDER BY id"""),
            ):
                params = (topic["id"], SOURCE_INSTITUTE) if key == "assignments" else (topic["id"],)
                topic[key] = [dict(row) for row in conn.execute(query, params).fetchall()]
            chapter["topics"].append(topic)
        result.append(chapter)
    return result


def _safe_url(value):
    try:
        url = urlsplit(value or "")
    except ValueError:
        return ""
    return value if url.scheme in {"https", "http"} and url.hostname and not url.username else ""


def _asset_key(path):
    # Use only storage keys referenced by the authorized curriculum.
    raw = (path or "").replace("\\", "/").lstrip("/")
    if not raw or ":" in raw or "%" in raw or any(part in {"", ".", ".."} for part in raw.split("/")):
        return None
    if raw.startswith(("uploads/submissions/", "instance/uploads/submissions/", "uploads/student_documents/")):
        return None
    tenant_id, relative = parse_tenant_storage_path(raw)
    if tenant_id not in (None, SOURCE_INSTITUTE):
        return None
    if tenant_id is None:
        relative = map_local_path_to_gcs_path(relative)
    if relative.startswith(("documents/", "course_images/", "lms/pdfs/", "lms/downloads/", "lms/images/")):
        # Current LMS uploads use a single filename under these prefixes.
        if re.fullmatch(r"(?:documents|course_images(?:/inline)?|lms/(?:pdfs|downloads|images))/[^/]+", relative):
            return f"tenants/{tenant_id}/{relative}" if tenant_id else relative
    return None


def _program_resources(conn, program_id):
    return [dict(row) for row in conn.execute(
        """SELECT resource_title, resource_type, file_path FROM lms_program_resources
           WHERE program_id = ? AND is_active = 1 ORDER BY id""",
        (program_id,),
    ).fetchall()]


def _files(chapters, resources):
    yield from resources
    for chapter in chapters:
        for topic in chapter["topics"]:
            for key in ("lessons", "attachments", "assignments"):
                yield from topic[key]


def _asset_token(share_id, key):
    return hmac.new(current_app.secret_key.encode() if isinstance(current_app.secret_key, str)
                    else current_app.secret_key, f"lms-share:{share_id}:{key}".encode(), hashlib.sha256).hexdigest()


def _download_asset(storage, key):
    # Resolve both legacy and namespaced files under the source institute.
    return storage.download_shared_lms_asset(key, SOURCE_INSTITUTE)


@lms_admin_bp.get("/shared-programs")
@lms_content_manager_required
def shared_programs():
    institute_id = _staff_institute()
    conn = get_conn()
    try:
        recipient = _recipient(conn)
        outgoing = institute_id == SOURCE_INSTITUTE
        if outgoing and session.get("role") != "admin":
            abort(404)
        join = "LEFT JOIN" if outgoing else "JOIN"
        programs = conn.execute(
            f"""SELECT p.id, p.program_name, s.id AS share_id, s.allow_copy
                FROM lms_programs p {join} lms_program_shares s
                  ON s.program_id = p.id AND s.recipient_institute_id = ?
                WHERE {_SHAREABLE_PROGRAM}
                ORDER BY p.program_name, p.id""",
            (RECIPIENT_INSTITUTE, SOURCE_INSTITUTE),
        ).fetchall() if recipient else []
        return render_template("shared_programs.html", programs=programs, outgoing=outgoing, recipient=recipient)
    finally:
        conn.close()


@lms_admin_bp.post("/shared-programs/<int:program_id>/access")
@admin_required
def set_program_share(program_id):
    if _staff_institute() != SOURCE_INSTITUTE:
        abort(404)
    access = request.form.get("access")
    if access not in {"read", "copy", "revoke"}:
        abort(400)
    conn = get_conn()
    try:
        if not _recipient(conn):
            abort(404)
        program = conn.execute(
            f"SELECT p.id FROM lms_programs p WHERE p.id = ? AND {_SHAREABLE_PROGRAM}",
            (program_id, SOURCE_INSTITUTE),
        ).fetchone()
        if not program:
            abort(404)
        if access == "revoke":
            conn.execute(
                "DELETE FROM lms_program_shares WHERE program_id = ? AND recipient_institute_id = ?",
                (program_id, RECIPIENT_INSTITUTE),
            )
        else:
            allow_copy = int(access == "copy")
            conn.execute(
                """INSERT INTO lms_program_shares (id, program_id, recipient_institute_id, allow_copy)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (program_id, recipient_institute_id) DO UPDATE SET allow_copy = ?""",
                (uuid4().hex, program_id, RECIPIENT_INSTITUTE, allow_copy, allow_copy),
            )
        conn.commit()
        flash("Program access updated.", "success")
        return redirect(url_for("lms_admin.shared_programs"))
    finally:
        conn.close()


@lms_admin_bp.get("/shared-programs/<share_id>")
@lms_content_manager_required
def view_shared_program(share_id):
    conn = get_conn()
    try:
        share = _get_share(conn, share_id)
        chapters = _curriculum(conn, share["id"])
        resources = _program_resources(conn, share["id"])
        for row in _files(chapters, resources):
            key = _asset_key(row["file_path"])
            row["download"] = url_for("lms_admin.shared_program_file", share_id=share_id,
                                      token=_asset_token(share_id, key)) if key else _safe_url(row["file_path"])
            if "external_url" in row:
                row["external_url"] = _safe_url(row["external_url"])
        courses = conn.execute(
            "SELECT id, course_name FROM courses WHERE institute_id = ? AND is_active = 1 ORDER BY course_name",
            (RECIPIENT_INSTITUTE,),
        ).fetchall() if share["allow_copy"] and session.get("role") == "admin" else []
        return render_template("shared_program.html", program=share, chapters=chapters, share_id=share_id,
                               resources=resources, courses=courses, copy_request=uuid4().hex,
                               clean=sanitize_rich_text), {
                                   "Cache-Control": "private, no-store",
                               }
    finally:
        conn.close()


@lms_admin_bp.get("/shared-programs/<share_id>/files/<token>")
@lms_content_manager_required
def shared_program_file(share_id, token):
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        abort(404)
    conn = get_conn()
    try:
        share = _get_share(conn, share_id)
        for row in _files(_curriculum(conn, share["id"]), _program_resources(conn, share["id"])):
            key = _asset_key(row["file_path"])
            if key and hmac.compare_digest(_asset_token(share_id, key), token):
                try:
                    data = _download_asset(get_storage_service(), key)
                except (FileNotFoundError, OSError):
                    abort(404)
                response = send_file(BytesIO(data), download_name=key.rsplit("/", 1)[-1],
                                     as_attachment=True, max_age=0)
                response.headers["Cache-Control"] = "private, no-store"
                response.headers["X-Content-Type-Options"] = "nosniff"
                return response
        abort(404)
    finally:
        conn.close()


def _copy_topic(cur, topic, chapter_id, now, copy_asset):
    cur.execute(
        """INSERT INTO lms_master_topics
           (master_chapter_id, title, short_description, topic_order, status, institute_id, is_shared,
            created_at, updated_at)
           VALUES (?, ?, ?, ?, 'active', ?, 0, ?, ?)""",
        (chapter_id, topic["title"], topic["short_description"], topic["topic_order"],
         RECIPIENT_INSTITUTE, now, now),
    )
    topic_id = cur.lastrowid
    bridge_id = _ensure_master_bridge_topic(cur, topic_id, topic["title"])
    for row in topic["lessons"]:
        cur.execute(
            """INSERT INTO lms_topic_contents
               (topic_id, master_topic_id, content_title, content_mode, content_body, external_url,
                file_path, hotspots_json, display_order, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (bridge_id, topic_id, row["content_title"], row["content_mode"], _lesson_body(row),
             _safe_url(row["external_url"]), copy_asset(row["file_path"]), row["hotspots_json"],
             row["display_order"], now, now),
        )
    for row in topic["attachments"]:
        cur.execute(
            """INSERT INTO lms_topic_attachments
               (topic_id, master_topic_id, attachment_type, file_name, file_size, file_path,
                description, uploaded_by, is_required, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (bridge_id, topic_id, row["attachment_type"], row["file_name"], row["file_size"],
             copy_asset(row["file_path"]), row["description"], session["user_id"], row["is_required"], now, now),
        )
    for row in topic["assignments"]:
        cur.execute(
            """INSERT INTO lms_assignments
               (master_topic_id, title, description, file_path, original_filename, uploaded_by,
                created_at, updated_at, institute_id, max_score, passing_score, completion_rule,
                allow_late_submission, max_attempts, is_required)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (topic_id, row["title"], sanitize_rich_text(row["description"]), copy_asset(row["file_path"]),
             row["original_filename"], session["user_id"], now, now, RECIPIENT_INSTITUTE, row["max_score"],
             row["passing_score"], row["completion_rule"], row["allow_late_submission"], row["max_attempts"],
             row["is_required"]),
        )


def _lesson_body(row):
    if row["content_mode"] in {"rich_text", "html", "interactive_image"}:
        return sanitize_rich_text(row["content_body"])
    return row["content_body"]


@lms_admin_bp.post("/shared-programs/<share_id>/copy")
@admin_required
def copy_shared_program(share_id):
    copy_request = request.form.get("copy_request", "")
    if not re.fullmatch(r"[a-f0-9]{32}", copy_request):
        abort(400)
    slug = f"shared-copy-{copy_request}"
    conn = get_conn()
    copied_files = {}
    storage = None
    try:
        share = _get_share(conn, share_id)
        if not share["allow_copy"]:
            abort(404)
        duplicate = conn.execute(
            "SELECT id FROM lms_programs WHERE slug = ? AND institute_id = ? AND is_deleted = 0",
            (slug, RECIPIENT_INSTITUTE),
        ).fetchone()
        if duplicate:
            return redirect(url_for("lms_admin.program_edit", program_id=duplicate["id"]))
        course_id = request.form.get("course_id", type=int)
        if request.form.get("course_id") and (
            not course_id or not conn.execute(
                "SELECT id FROM courses WHERE id = ? AND institute_id = ? AND is_active = 1",
                (course_id, RECIPIENT_INSTITUTE),
            ).fetchone()
        ):
            abort(400)

        storage = get_storage_service()

        def copy_asset(path):
            if not path:
                return path
            key = _asset_key(path)
            if not key:
                if _safe_url(path):
                    return path
                raise ValueError("A curriculum file uses an unsupported storage path.")
            if key not in copied_files:
                filename = secure_filename(key.rsplit("/", 1)[-1]) or "material"
                destination = f"tenants/{RECIPIENT_INSTITUTE}/lms/shared-copies/{uuid4().hex}/{filename}"
                data = _download_asset(storage, key)
                copied_files[key] = destination
                storage.upload_file(data, destination, content_type=mimetypes.guess_type(filename)[0],
                                    transaction_conn=conn)
            return copied_files[key]

        now = datetime.now().isoformat(timespec="seconds")
        title = f"{share['program_name']} (Copy)"
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO lms_programs
               (course_id, program_name, program_reference_name, slug, description, is_published,
                is_active, is_deleted, institute_id, created_by, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 0, 1, 0, ?, ?, ?, ?)""",
            (course_id, title, share["program_name"], slug, share["description"],
             RECIPIENT_INSTITUTE, session["user_id"], now, now),
        )
        new_program_id = cur.lastrowid
        for chapter in _curriculum(conn, share["id"]):
            cur.execute(
                """INSERT INTO lms_master_chapters
                   (title, description, status, institute_id, is_shared, created_by, created_at, updated_at)
                   VALUES (?, ?, 'active', ?, 0, ?, ?, ?)""",
                (chapter["title"], chapter["description"], RECIPIENT_INSTITUTE, session["user_id"], now, now),
            )
            chapter_id = cur.lastrowid
            conn.execute(
                """INSERT INTO lms_program_chapters
                   (program_id, master_chapter_id, chapter_order, custom_title, is_visible, created_at)
                   VALUES (?, ?, ?, ?, 1, ?)""",
                (new_program_id, chapter_id, chapter["chapter_order"], chapter["custom_title"], now),
            )
            for topic in chapter["topics"]:
                _copy_topic(cur, topic, chapter_id, now, copy_asset)
        for resource in _program_resources(conn, share["id"]):
            conn.execute(
                """INSERT INTO lms_program_resources
                   (program_id, resource_title, resource_type, file_path, is_active, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 1, ?, ?)""",
                (new_program_id, resource["resource_title"], resource["resource_type"],
                 copy_asset(resource["file_path"]), now, now),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        for destination in copied_files.values():
            try:
                storage.delete_file(destination)
            except Exception:
                current_app.logger.exception("Could not clean up shared program copy file")
        if not copied_files and storage is None:
            raise
        duplicate = conn.execute(
            "SELECT id FROM lms_programs WHERE slug = ? AND institute_id = ? AND is_deleted = 0",
            (slug, RECIPIENT_INSTITUTE),
        ).fetchone()
        if duplicate:
            return redirect(url_for("lms_admin.program_edit", program_id=duplicate["id"]))
        current_app.logger.exception("Could not copy shared LMS program")
        flash("The copy could not be created. Check the source files and available storage.", "danger")
        return redirect(url_for("lms_admin.view_shared_program", share_id=share_id))
    finally:
        conn.close()
    flash("Editable draft created in your institute.", "success")
    return redirect(url_for("lms_admin.program_edit", program_id=new_program_id))
