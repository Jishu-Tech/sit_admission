from flask import (
    Flask, render_template, request, jsonify,
    send_file, abort, redirect, url_for, session
)
from functools import wraps
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException

from db import get_connection
from config import SECRET_KEY
from decimal import Decimal, InvalidOperation
from datetime import date, datetime
from io import BytesIO
import json
import re
import secrets


app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024


def counsellor_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not session.get("counsellor_id"):
            return redirect(url_for("counsellor_login"))
        return func(*args, **kwargs)
    return wrapper


def block_counsellor_from_admin_actions():
    # Counsellors are read-only. Existing admin login/authentication,
    # if any, should remain responsible for protecting admin routes.
    if session.get("counsellor_id"):
        abort(403)

PENDING_TABLE = "apply_student_details"
APPROVED_TABLE = "apply_student_record"

IMAGE_EXTENSIONS = {"jpg", "jpeg", "png"}
DOCUMENT_EXTENSIONS = {"jpg", "jpeg", "png", "pdf"}

DOCUMENT_NAMES = {
    1: "Passport Photo",
    2: "10th Admit Card",
    3: "10th Marksheet",
    4: "12th Marksheet",
    5: "Diploma Marksheet",
    6: "Graduation Marksheet",
    7: "Transfer Certificate",
    8: "Entrance Admit Card",
    9: "Entrance Exam Rank Card",
    10: "Aadhaar Card",
    11: "Guardian's PAN Card",
    12: "Anti-Ragging Affidavit",
    13: "Domicile Certificate",
    14: "Bank Passbook"
}

REQUIRED_DOCUMENTS = {1, 2, 3, 4, 6, 10, 11}

SIGNATURE_NAMES = {
    "Parent / Guardian Signature",
    "Admission Cell Signature",
    "Candidate Signature",
    "Guardian Signature"
}


# =====================================================
# HELPER FUNCTIONS
# =====================================================

def get_text(source, key):
    value = source.get(key, "")
    return str(value).strip() if value is not None else ""


def normalize_rec_id(value):
    return str(value or "").strip().upper()


def generate_student_id(cursor):
    """Generate a unique Student ID in SIT-YEAR-###### format."""
    year = date.today().year
    while True:
        number = secrets.randbelow(900000) + 100000
        student_id = f"SIT-{year}-{number}"
        cursor.execute(f"""
            SELECT id
            FROM {APPROVED_TABLE}
            WHERE student_id = %s
            LIMIT 1
        """, (student_id,))
        if not cursor.fetchone():
            return student_id


def get_decimal(value):
    if value is None or not str(value).strip():
        return None

    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def get_date(value):
    if not value:
        return None

    if isinstance(value, date):
        return value

    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def get_amount_from_text(value):
    if not value:
        return None

    match = re.search(
        r"\d+(?:\.\d{1,2})?",
        str(value).replace(",", "")
    )

    return get_decimal(match.group()) if match else None


def allowed_file(filename, extensions):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in extensions
    )


def error_response(message, status=400):
    return jsonify({
        "success": False,
        "message": message
    }), status


def parse_form_data(raw_data):
    try:
        data = json.loads(raw_data) if raw_data else {}
        return data if isinstance(data, dict) else {}

    except (json.JSONDecodeError, TypeError):
        return {}


def safe_rollback(connection):
    if connection:
        try:
            connection.rollback()
        except Exception:
            app.logger.exception("ROLLBACK ERROR")


def close_database(cursor, connection):
    if cursor:
        try:
            cursor.close()
        except Exception:
            app.logger.exception("CURSOR CLOSE ERROR")

    if connection:
        try:
            connection.close()
        except Exception:
            app.logger.exception("CONNECTION CLOSE ERROR")


def get_application_form_data(form_data):
    data = parse_form_data(form_data)

    if isinstance(data.get("student_data"), dict):
        return data["student_data"]

    return data


# =====================================================
# APPROVED STUDENT FETCH BY REC_ID
# =====================================================

def get_student_by_rec_id(cursor, rec_id):

    rec_id = normalize_rec_id(rec_id)

    if not rec_id:
        return None

    cursor.execute(f"""
        SELECT *
        FROM {APPROVED_TABLE}
        WHERE UPPER(TRIM(rec_id)) = %s
        LIMIT 1
    """, (rec_id,))

    student = cursor.fetchone()

    if student:
        student["_record_type"] = "approved"

    return student


# =====================================================
# DOCUMENT HELPERS
# =====================================================

def prepare_document_rows(all_documents):

    document_rows = []

    for doc_id, doc_name in DOCUMENT_NAMES.items():

        files = [
            doc for doc in all_documents
            if doc["document_name"] == doc_name
            and doc.get("file_name")
        ]

        document_rows.append({
            "id": doc_id,
            "document_name": doc_name,
            "files": files,
            "status": "Yes" if files else "N/A"
        })

    signatures = [
        doc for doc in all_documents
        if doc["document_name"] in SIGNATURE_NAMES
    ]

    return document_rows, signatures


def validate_application_documents(all_documents):

    passport_count = 0
    uploaded_names = set()

    for doc in all_documents:

        if not doc.get("file_name"):
            continue

        name = doc["document_name"]

        if name == "Passport Photo":
            passport_count += 1

        uploaded_names.add(name)

    missing_documents = [
        DOCUMENT_NAMES[doc_id]
        for doc_id in REQUIRED_DOCUMENTS
        if DOCUMENT_NAMES[doc_id] not in uploaded_names
    ]

    if passport_count != 1:
        missing_documents.append(
            "Passport Photo must have exactly one file"
        )

    return missing_documents


def get_application_document_status(documents):

    uploaded_names = {
        doc["document_name"]
        for doc in documents
        if doc["document_name"] in DOCUMENT_NAMES.values()
        and doc["file_name"]
        and doc["status"] == "Yes"
    }

    missing = [
        DOCUMENT_NAMES[doc_id]
        for doc_id in REQUIRED_DOCUMENTS
        if DOCUMENT_NAMES[doc_id] not in uploaded_names
    ]

    passport_count = sum(
        1 for doc in documents
        if doc["document_name"] == "Passport Photo"
        and doc["file_name"]
        and doc["status"] == "Yes"
    )

    if passport_count != 1:
        missing.append(
            "Passport Photo must have exactly one file"
        )

    return missing


# =====================================================
# HOME PAGES
# =====================================================

@app.route("/")
def home():
    return render_template("home.html")


@app.route("/fst.html")
def fst():
    return render_template("fst.html")


@app.route("/1st.html")
def first():
    return render_template("1st.html")


@app.route("/2nd.html")
def second():
    rec_id = normalize_rec_id(request.args.get("rec_id", ""))
    return render_template("2nd.html", rec_id=rec_id)

@app.route("/fees")
def fees_page():
    return render_template("fees.html")

@app.route("/pending-documents/<path:rec_id>", methods=["GET"])
def pending_documents(rec_id):

    connection = cursor = None

    try:
        rec_id = normalize_rec_id(rec_id)

        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT id, rec_id, candidate, form_data
            FROM apply_student_details
            WHERE UPPER(TRIM(rec_id)) = %s
              AND application_status = 'Pending'
            LIMIT 1
        """, (rec_id,))

        application = cursor.fetchone()

        if not application:
            return jsonify({
                "success": False,
                "message": "Pending application not found."
            }), 404

        # Get candidate name directly from database
        candidate = str(
            application.get("candidate") or ""
        ).strip()

        # Fallback: get candidate from form_data
        if not candidate:
            saved_data = parse_form_data(
                application.get("form_data")
            )

            candidate = str(
                saved_data.get("candidate") or ""
            ).strip()

            if not candidate:
                recommendation = saved_data.get(
                    "recommendation", {}
                )

                if isinstance(recommendation, dict):
                    candidate = str(
                        recommendation.get("candidate") or ""
                    ).strip()

        # Fetch uploaded documents
        cursor.execute("""
            SELECT id, document_name, file_name, status
            FROM document
            WHERE apply_id = %s
              AND file_name IS NOT NULL
              AND status = 'Yes'
            ORDER BY id DESC
        """, (application["id"],))

        documents = cursor.fetchall()

        uploaded_list = []
        file_urls = {}

        for doc in documents:

            doc_name = doc["document_name"]

            if doc_name not in DOCUMENT_NAMES.values():
                continue

            if doc_name not in uploaded_list:
                uploaded_list.append(doc_name)

            for doc_id, name in DOCUMENT_NAMES.items():

                if name == doc_name:
                    if str(doc_id) not in file_urls:
                        file_urls[str(doc_id)] = url_for(
                            "view_document",
                            document_id=doc["id"]
                        )
                    break

        return jsonify({
            "success": True,
            "candidate": candidate or "Not Found",
            "rec_id": application["rec_id"],
            "uploaded_list": uploaded_list,
            "file_urls": file_urls
        })

    except Exception:
        app.logger.exception("PENDING DOCUMENT FETCH ERROR")

        return jsonify({
            "success": False,
            "message": "Unable to fetch candidate information."
        }), 500

    finally:
        close_database(cursor, connection)
# =====================================================
# ADMISSION FORM
# FETCH ONLY APPROVED RECORD + UPLOADED DOCUMENTS
# =====================================================

@app.route("/admission.html")
def admission():

    rec_id = normalize_rec_id(
        request.args.get("rec_id", "")
    )

    student_data = {}
    uploaded_documents = []
    student_found = False
    error = ""

    connection = cursor = None

    try:

        if rec_id:

            connection = get_connection()
            cursor = connection.cursor(dictionary=True)

            # Search ONLY in apply_student_record
            student = get_student_by_rec_id(cursor, rec_id)

            if student:

                student_found = True

                # Parse saved form data from database
                form_data = get_application_form_data(
                    student.get("form_data")
                )

                if not isinstance(form_data, dict):
                    form_data = {}

                # Database values
                database_values = {

                    "rec_id": student.get("rec_id") or "",

                    "student_id": student.get("student_id") or "",

                    "candidate": student.get("candidate") or "",

                    "guardian": student.get("guardian") or "",

                    "department": student.get("department") or "",

                    "admission_type": student.get("admission_type") or "",

                    "total_fees": str(
                        student.get("total_fees") or ""
                    ),

                    "amount_paid": str(
                        student.get("amount_paid") or 0
                    ),

                    "amount_due": str(
                        student.get("amount_due") or 0
                    ),

                    "amount_paid_date": (
                        student["amount_paid_date"].isoformat()
                        if student.get("amount_paid_date")
                        else ""
                    ),

                    "due_date": (
                        student["due_date"].isoformat()
                        if student.get("due_date")
                        else ""
                    ),

                    "admission_mode": (
                        student.get("admission_mode") or ""
                    ),

                    "address": student.get("address") or "",

                    "documents_pending": (
                        student.get("documents_pending") or ""
                    )
                }

                # Fill missing values in saved form data
                for key, value in database_values.items():

                    if form_data.get(key) in (None, ""):
                        form_data[key] = value

                # Recommendation information
                recommendation = form_data.get(
                    "recommendation", {}
                )

                if not isinstance(recommendation, dict):
                    recommendation = {}

                recommendation.update(database_values)

                form_data["recommendation"] = recommendation

                # IMPORTANT:
                # admission.html reads studentData.form_data
                # So send data in this structure.
                student_data = {
                    "form_data": form_data,
                    "recommendation": recommendation,
                    **database_values,
                    "_record_type": "approved"
                }

                # Fetch documents using approved admission ID
                cursor.execute("""
                    SELECT
                        id,
                        admission_id,
                        document_name,
                        status,
                        file_name,
                        file_type,
                        created_at
                    FROM document
                    WHERE admission_id = %s
                    ORDER BY id DESC
                """, (student["id"],))

                uploaded_documents = cursor.fetchall()

            else:

                error = (
                    "No approved student found for this "
                    "Recommendation ID."
                )

    except Exception:

        app.logger.exception("ADMISSION AUTO FILL ERROR")

        error = (
            "Unable to load student information from database."
        )

    finally:

        close_database(cursor, connection)

        return render_template(
            "admission.html",
            student_data=student_data,
            student_found=student_found,
            rec_id=rec_id,
            uploaded_documents=uploaded_documents,
            error=error
        )
# =====================================================
# 1. SAVE / UPDATE STUDENT APPLICATION
# =====================================================

@app.route("/save-admission", methods=["POST"])
def save_admission():

    connection = cursor = None

    try:

        recommendation_raw = get_text(
            request.form,
            "recommendation_data"
        )

        recommendation_data = {}

        if recommendation_raw:

            try:
                recommendation_data = json.loads(
                    recommendation_raw
                )

            except json.JSONDecodeError:
                return error_response(
                    "Invalid recommendation data."
                )

        if not isinstance(recommendation_data, dict):
            recommendation_data = {}

        recommendation = recommendation_data.get(
            "recommendation",
            recommendation_data
        )

        if not isinstance(recommendation, dict):
            recommendation = {}

        rec_id = normalize_rec_id(
            get_text(request.form, "rec_id")
            or recommendation.get("rec_id", "")
        )

        candidate = (
            get_text(request.form, "candidate")
            or str(recommendation.get("candidate", "")).strip()
        )

        guardian = (
            get_text(request.form, "guardian")
            or str(recommendation.get("guardian", "")).strip()
            or str(recommendation.get("father_name", "")).strip()
            or get_text(request.form, "father_name")
            or "Not Provided"
        )

        department = (
            get_text(request.form, "department")
            or str(recommendation.get("department", "")).strip()
        )

        admission_type = (
            get_text(request.form, "admission_type")
            or str(recommendation.get("admission_type", "")).strip()
        )

        if admission_type == "Direct":
            admission_type = "Full"

        elif admission_type == "Counseling":
            admission_type = "Provisional"

        admission_mode = (
            get_text(request.form, "admission_mode")
            or str(recommendation.get("admission_mode", "")).strip()
        )

        total_fees_raw = (
            get_text(request.form, "total_fees")
            or str(recommendation.get("total_fees", ""))
        )

        amount_paid_raw = (
            get_text(request.form, "amount_paid")
            or str(recommendation.get("amount_paid", "0"))
        )

        amount_paid_date_raw = (
            get_text(request.form, "amount_paid_date")
            or str(recommendation.get("amount_paid_date", ""))
        )

        due_date_raw = (
            get_text(request.form, "due_date")
            or str(recommendation.get("due_date", ""))
        )

        documents_pending = (
            get_text(request.form, "documents_pending")
            or str(recommendation.get("documents_pending", ""))
        )

        if not rec_id:
            return error_response(
                "Recommendation ID is missing."
            )

        if not candidate or not department:
            return error_response(
                "Candidate and Department are required."
            )

        if admission_type not in ("Full", "Provisional"):
            return error_response(
                "Invalid Admission Type."
            )

        total_fees = get_decimal(total_fees_raw)

        amount_paid = get_amount_from_text(
            amount_paid_raw
        )

        amount_paid_date = get_date(
            amount_paid_date_raw
        )

        due_date = get_date(
            due_date_raw
        )

        if total_fees is None or total_fees < 0:
            return error_response(
                "Invalid Total Admission Fee."
            )

        if amount_paid is None:
            amount_paid = Decimal("0.00")

        if amount_paid < 0:
            return error_response(
                "Amount Paid cannot be negative."
            )

        if amount_paid > total_fees:
            return error_response(
                "Amount Paid cannot be greater than Total Admission Fee."
            )

        if amount_paid_date_raw and amount_paid_date is None:
            return error_response(
                "Invalid Amount Paid Date."
            )

        if due_date_raw and due_date is None:
            return error_response(
                "Invalid Due Date."
            )

        amount_due = max(
            total_fees - amount_paid,
            Decimal("0.00")
        )

        complete_form_data = request.form.to_dict(
            flat=True
        )

        complete_form_data["recommendation"] = {
            **recommendation,
            "rec_id": rec_id,
            "candidate": candidate,
            "guardian": guardian,
            "department": department,
            "admission_type": admission_type,
            "total_fees": str(total_fees),
            "amount_paid": str(amount_paid),
            "amount_paid_date": amount_paid_date_raw,
            "amount_due": str(amount_due),
            "due_date": due_date_raw,
            "admission_mode": admission_mode,
            "documents_pending": documents_pending
        }

        complete_form_data["recommendation_data"] = (
            recommendation_data
        )

        connection = get_connection()
        cursor = connection.cursor()

        # Approved records cannot be overwritten
        cursor.execute(f"""
            SELECT id
            FROM {APPROVED_TABLE}
            WHERE UPPER(TRIM(rec_id)) = %s
            LIMIT 1
        """, (rec_id,))

        if cursor.fetchone():

            return error_response(
                "Recommendation ID already exists in approved "
                "records. It cannot be edited here.",
                409
            )

        # Check existing pending application
        cursor.execute(f"""
            SELECT id, application_status
            FROM {PENDING_TABLE}
            WHERE UPPER(TRIM(rec_id)) = %s
            LIMIT 1
        """, (rec_id,))

        existing = cursor.fetchone()

        values = (
            candidate,
            guardian,
            department,
            admission_type,
            total_fees,
            amount_paid,
            amount_paid_date,
            amount_due,
            due_date,
            admission_mode,
            get_text(request.form, "address") or None,
            documents_pending,
            json.dumps(
                complete_form_data,
                ensure_ascii=False
            )
        )

        if existing:

            apply_id, app_status = existing[0], existing[1]

            if app_status != "Pending":

                return error_response(
                    "This application is not pending "
                    "and cannot be edited.",
                    409
                )

            cursor.execute(f"""
                UPDATE {PENDING_TABLE}
                SET candidate=%s,
                    guardian=%s,
                    department=%s,
                    admission_type=%s,
                    total_fees=%s,
                    amount_paid=%s,
                    amount_paid_date=%s,
                    amount_due=%s,
                    due_date=%s,
                    admission_mode=%s,
                    address=%s,
                    documents_pending=%s,
                    form_data=%s
                WHERE id=%s
            """, values + (apply_id,))

        else:

            cursor.execute(f"""
                INSERT INTO {PENDING_TABLE} (
                    rec_id,
                    candidate,
                    guardian,
                    department,
                    admission_type,
                    total_fees,
                    amount_paid,
                    amount_paid_date,
                    amount_due,
                    due_date,
                    admission_mode,
                    address,
                    documents_pending,
                    form_data
                )
                VALUES (
                    %s,%s,%s,%s,%s,%s,%s,
                    %s,%s,%s,%s,%s,%s,%s
                )
            """, (rec_id,) + values)

            apply_id = cursor.lastrowid

        # Save new signatures
        signature_fields = [
            ("candidate_signature", "Candidate Signature"),
            ("guardian_signature", "Guardian Signature"),
            ("parent_signature", "Parent / Guardian Signature"),
            ("admission_signature", "Admission Cell Signature")
        ]

        for field_name, label in signature_fields:

            uploaded = request.files.get(field_name)

            if not uploaded or not uploaded.filename:
                continue

            filename = secure_filename(
                uploaded.filename
            )

            if not allowed_file(
                filename,
                IMAGE_EXTENSIONS
            ):
                raise ValueError(
                    f"{label} must be JPG, JPEG or PNG."
                )

            file_data = uploaded.read()

            if not file_data:
                raise ValueError(
                    f"{label} file is empty."
                )

            if len(file_data) > 2 * 1024 * 1024:
                raise ValueError(
                    f"{label} image must be below 2 MB."
                )

            cursor.execute("""
                DELETE FROM document
                WHERE apply_id = %s
                AND document_name = %s
            """, (apply_id, label))

            cursor.execute("""
                INSERT INTO document (
                    admission_id,
                    apply_id,
                    document_name,
                    status,
                    file_name,
                    file_type,
                    file_data
                )
                VALUES (NULL,%s,%s,'Yes',%s,%s,%s)
            """, (
                apply_id,
                label,
                filename,
                uploaded.mimetype or "image/jpeg",
                file_data
            ))

        connection.commit()

        return jsonify({
            "success": True,
            "message": (
                "Student application updated successfully."
                if existing
                else "Student application submitted successfully."
            ),
            "rec_id": rec_id,
            "apply_id": apply_id
        })

    except ValueError as e:

        safe_rollback(connection)

        return error_response(str(e))

    except Exception as e:

        safe_rollback(connection)

        app.logger.exception(
            "APPLICATION SAVING ERROR"
        )

        return error_response(
            "Application saving failed: " + str(e),
            500
        )

    finally:

        close_database(cursor, connection)


# =====================================================
# 2. SUBMIT STUDENT DOCUMENTS
# =====================================================

@app.route("/submit", methods=["POST"])
def submit_documents():

    connection = cursor = None

    try:

        rec_id = normalize_rec_id(
            get_text(request.form, "rec_id")
        )

        if not rec_id:
            return error_response(
                "Recommendation ID is missing."
            )

        connection = get_connection()
        cursor = connection.cursor()

        cursor.execute(f"""
            SELECT id, form_data, documents_pending
            FROM {PENDING_TABLE}
            WHERE UPPER(TRIM(rec_id)) = %s
            AND application_status = 'Pending'
            LIMIT 1
        """, (rec_id,))

        application = cursor.fetchone()

        if not application:
            return error_response(
                "Pending student application not found.",
                404
            )

        apply_id = application[0]
        raw_form_data = application[1]
        old_pending = application[2] or ""

        saved_data = parse_form_data(raw_form_data)

        prepared_documents = []
        checklist_data = {}

        uploaded_document_ids = set()

        # Process all 14 documents
        for doc_id, doc_name in DOCUMENT_NAMES.items():

            files = [
                f for f in request.files.getlist(
                    f"document_{doc_id}"
                )
                if f and f.filename and f.filename.strip()
            ]

            # Passport photo must be exactly one
            if doc_id == 1 and len(files) != 1:
                raise ValueError(
                    "Please upload exactly one Passport Photo."
                )

            # Mandatory documents
            if doc_id in REQUIRED_DOCUMENTS and not files:
                raise ValueError(
                    f"{doc_name} is mandatory. Please upload it."
                )

            status = "Yes" if files else "N/A"

            file_data_list = []

            for uploaded in files:

                filename = secure_filename(
                    uploaded.filename
                )

                if not allowed_file(
                    filename,
                    DOCUMENT_EXTENSIONS
                ):
                    raise ValueError(
                        f"Invalid file type for {doc_name}."
                    )

                data = uploaded.read()

                if not data:
                    raise ValueError(
                        f"{doc_name} file is empty."
                    )

                if len(data) > 10 * 1024 * 1024:
                    raise ValueError(
                        f"{doc_name} file must be below 10 MB."
                    )

                file_data_list.append((
                    filename,
                    uploaded.mimetype or
                    "application/octet-stream",
                    data
                ))

            if files:
                uploaded_document_ids.add(doc_id)

            prepared_documents.append((
                doc_name,
                status,
                file_data_list
            ))

            checklist_data[str(doc_id)] = {
                "document_name": doc_name,
                "status": status,
                "uploaded_files": len(file_data_list)
            }

        # Delete previous checklist records
        names = list(DOCUMENT_NAMES.values())

        placeholders = ",".join(
            ["%s"] * len(names)
        )

        cursor.execute(
            f"""
            DELETE FROM document
            WHERE apply_id = %s
            AND document_name IN ({placeholders})
            """,
            (apply_id, *names)
        )

        # Save uploaded documents
        for doc_name, status, file_list in prepared_documents:

            if file_list:

                for filename, mime_type, data in file_list:

                    cursor.execute("""
                        INSERT INTO document (
                            admission_id,
                            apply_id,
                            document_name,
                            status,
                            file_name,
                            file_type,
                            file_data
                        )
                        VALUES (NULL,%s,%s,%s,%s,%s,%s)
                    """, (
                        apply_id,
                        doc_name,
                        status,
                        filename,
                        mime_type,
                        data
                    ))

            else:

                cursor.execute("""
                    INSERT INTO document (
                        admission_id,
                        apply_id,
                        document_name,
                        status,
                        file_name,
                        file_type,
                        file_data
                    )
                    VALUES (NULL,%s,%s,'N/A',NULL,NULL,NULL)
                """, (
                    apply_id,
                    doc_name
                ))

        # Update checklist in form_data
        saved_data["document_checklist"] = {
            "documents": checklist_data
        }

        # -------------------------------------------------
        # REMOVE ONLY UPLOADED DOCUMENTS FROM PENDING LIST
        # -------------------------------------------------

        pending_text = old_pending.strip()

        # Also use pending text submitted from checklist page
        submitted_pending = get_text(
            request.form,
            "documents_pending"
        ).strip()

        if submitted_pending:
            pending_text = submitted_pending

        # Document names which were uploaded successfully
        uploaded_names = {
            DOCUMENT_NAMES[doc_id].strip().lower()
            for doc_id in uploaded_document_ids
        }

        # Split pending items by newline, comma or semicolon
        pending_items = [
            item.strip()
            for item in pending_text.replace(
                ";", "\n"
            ).replace(
                ",", "\n"
            ).splitlines()
            if item.strip()
        ]

        remaining_items = []

        for item in pending_items:

            normalized_item = item.strip().lower()

            # Remove only exact uploaded document names
            if normalized_item in uploaded_names:
                continue

            remaining_items.append(item)

        remaining_pending = "\n".join(
            remaining_items
        )

        # Save remaining pending documents to database
        saved_data["documents_pending"] = remaining_pending

        cursor.execute(f"""
            UPDATE {PENDING_TABLE}
            SET form_data = %s,
                documents_pending = %s
            WHERE id = %s
        """, (
            json.dumps(
                saved_data,
                ensure_ascii=False
            ),
            remaining_pending,
            apply_id
        ))

        connection.commit()

        return jsonify({
            "success": True,
            "message": "Application documents submitted successfully.",
            "rec_id": rec_id,
            "apply_id": apply_id,
            "documents_pending": remaining_pending
        })

    except ValueError as e:

        safe_rollback(connection)

        return error_response(str(e))

    except Exception as e:

        safe_rollback(connection)

        app.logger.exception(
            "DOCUMENT SUBMISSION ERROR"
        )

        return error_response(
            str(e),
            500
        )

    finally:

        close_database(cursor, connection)



# =====================================================
# COUNSELLOR LOGIN + APPLICATION VIEW LOCK
# =====================================================

@app.route("/counsellor-login", methods=["GET", "POST"])
def counsellor_login():

    if session.get("counsellor_id"):
        return redirect(url_for("counsellor_dashboard"))

    error = ""

    if request.method == "POST":
        counsellor_id = get_text(request.form, "counsellor_id").upper()
        password = get_text(request.form, "password")
        connection = cursor = None

        try:
            connection = get_connection()
            cursor = connection.cursor(dictionary=True)
            cursor.execute("""
                SELECT counsellor_id, name
                FROM counsellors
                WHERE UPPER(counsellor_id) = %s
                  AND password = %s
                  AND is_active = 1
                LIMIT 1
            """, (counsellor_id, password))
            counsellor = cursor.fetchone()

            if counsellor:
                session.clear()
                session["counsellor_id"] = counsellor["counsellor_id"]
                session["counsellor_name"] = counsellor["name"]
                return redirect(url_for("counsellor_dashboard"))

            error = "Invalid Counsellor ID or password."

        except Exception:
            app.logger.exception("COUNSELLOR LOGIN ERROR")
            error = "Login failed. Please try again."

        finally:
            close_database(cursor, connection)

    return render_template("counsellor_login.html", error=error)


@app.route("/counsellor-logout", methods=["POST", "GET"])
@counsellor_required
def counsellor_logout():
    # The active page releases its own lock using pagehide before logout.
    session.clear()
    return redirect(url_for("counsellor_login"))


@app.route("/counsellor-dashboard")
@counsellor_required
def counsellor_dashboard():

    connection = cursor = None

    try:
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        # Automatically clear locks abandoned for more than three minutes.
        cursor.execute(f"""
            UPDATE {PENDING_TABLE}
            SET viewing_counsellor_id = NULL,
                viewing_since = NULL
            WHERE viewing_since IS NOT NULL
              AND viewing_since < DATE_SUB(NOW(), INTERVAL 3 MINUTE)
        """)
        connection.commit()

        cursor.execute(f"""
            SELECT a.*,
                   (a.viewing_since IS NULL OR
                    a.viewing_since < DATE_SUB(NOW(), INTERVAL 3 MINUTE)) AS lock_expired
            FROM {PENDING_TABLE} a
            WHERE a.application_status = 'Pending'
              AND (
                    a.last_pulled_counsellor_id IS NULL
                    OR TRIM(a.last_pulled_counsellor_id) = ''
                    OR UPPER(TRIM(a.last_pulled_counsellor_id)) = UPPER(%s)
              )
            ORDER BY a.id DESC
        """, (session.get("counsellor_id"),))
        admissions = cursor.fetchall()

        current_id = session.get("counsellor_id")
        for item in admissions:
            holder = item.get("viewing_counsellor_id")
            item["can_open"] = (
                not holder or item.get("lock_expired") or holder == current_id
            )
            # Do not expose counsellor identity/assignment columns in this view.
            item.pop("viewing_counsellor_id", None)
            item.pop("last_pulled_counsellor_id", None)
            item.pop("viewing_since", None)

        # Applications last pulled by the logged-in counsellor (pending).
        cursor.execute(f"""
            SELECT id, rec_id, candidate, department,
                   application_status AS record_status,
                   last_pulled_at, 'pending' AS record_type
            FROM {PENDING_TABLE}
            WHERE last_pulled_counsellor_id = %s
            ORDER BY last_pulled_at DESC, id DESC
        """, (current_id,))
        my_pulled_applications = cursor.fetchall()

        # Keep approved applications in this counsellor's own pull list too.
        cursor.execute(f"""
            SELECT id, rec_id, candidate, department,
                   'Approved' AS record_status,
                   last_pulled_at, 'final' AS record_type
            FROM {APPROVED_TABLE}
            WHERE last_pulled_counsellor_id = %s
            ORDER BY last_pulled_at DESC, id DESC
        """, (current_id,))
        my_pulled_applications.extend(cursor.fetchall())
        my_pulled_applications.sort(
            key=lambda row: row.get("last_pulled_at") or datetime.min,
            reverse=True
        )

        return render_template(
            "counsellor_dashboard.html",
            # Support both names used by dashboard template versions.
            applications=admissions,
            admissions=admissions,
            my_pulled_applications=my_pulled_applications,
            counsellor_id=current_id,
            counsellor_name=session.get("counsellor_name", "")
        )

    except Exception as e:
        app.logger.exception("COUNSELLOR DASHBOARD ERROR")
        return f"Counsellor Dashboard Error: {str(e)}", 500

    finally:
        close_database(cursor, connection)


@app.route("/counsellor-view/<int:admission_id>")
@counsellor_required
def counsellor_view(admission_id):
    connection = cursor = None
    current_id = str(session.get("counsellor_id") or "").strip()

    try:
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)
        connection.start_transaction()

        cursor.execute(f"""
            SELECT id, application_status, viewing_counsellor_id,
                   last_pulled_counsellor_id,
                   (viewing_since IS NULL OR
                    viewing_since < DATE_SUB(NOW(), INTERVAL 3 MINUTE)) AS lock_expired
            FROM {PENDING_TABLE}
            WHERE id = %s
            FOR UPDATE
        """, (admission_id,))
        lock_row = cursor.fetchone()

        if not lock_row or lock_row.get("application_status") != "Pending":
            connection.rollback()
            abort(404)

        # The first counsellor to open an unassigned application owns it permanently.
        assigned_id = str(lock_row.get("last_pulled_counsellor_id") or "").strip()
        if assigned_id and assigned_id.upper() != current_id.upper():
            connection.rollback()
            abort(403)

        # The temporary viewing lock prevents simultaneous editing/viewing.
        holder = str(lock_row.get("viewing_counsellor_id") or "").strip()
        if holder and holder != current_id and not lock_row.get("lock_expired"):
            connection.rollback()
            return (
                "This application is currently being viewed by another counsellor. "
                "Please try again later.", 409
            )

        if not assigned_id:
            cursor.execute(f"""
                UPDATE {PENDING_TABLE}
                SET viewing_counsellor_id = %s,
                    viewing_since = NOW(),
                    last_pulled_counsellor_id = %s,
                    last_pulled_at = NOW()
                WHERE id = %s
            """, (current_id, current_id, admission_id))
        else:
            cursor.execute(f"""
                UPDATE {PENDING_TABLE}
                SET viewing_counsellor_id = %s,
                    viewing_since = NOW()
                WHERE id = %s
            """, (current_id, admission_id))

        connection.commit()

        cursor.execute(f"""
            SELECT * FROM {PENDING_TABLE}
            WHERE id = %s AND application_status = 'Pending'
              AND last_pulled_counsellor_id = %s
        """, (admission_id, current_id))
        admission = cursor.fetchone()
        if not admission:
            abort(404)

        total = get_decimal(admission.get("total_fees"))
        paid = get_decimal(admission.get("amount_paid"))
        if total is not None and paid is not None:
            admission["amount_due"] = max(total - paid, Decimal("0.00"))

        admission["form_data"] = parse_form_data(admission.get("form_data"))
        admission["form_data"]["_last_pulled_counsellor_id"] = current_id
        admission["form_data"]["_last_pulled_at"] = str(
            admission.get("last_pulled_at") or ""
        )

        cursor.execute(f"""
            UPDATE {PENDING_TABLE}
            SET form_data = %s
            WHERE id = %s AND last_pulled_counsellor_id = %s
        """, (
            json.dumps(admission["form_data"], ensure_ascii=False),
            admission_id,
            current_id
        ))
        connection.commit()

        # Keep assignment metadata in the database, but hide it from the counsellor UI.
        admission["form_data"].pop("_last_pulled_counsellor_id", None)
        admission["form_data"].pop("_last_pulled_at", None)
        admission.pop("last_pulled_counsellor_id", None)
        admission.pop("last_pulled_at", None)
        admission.pop("viewing_counsellor_id", None)
        admission.pop("viewing_since", None)

        cursor.execute("""
            SELECT id, document_name, status, file_name, file_type, created_at
            FROM document
            WHERE apply_id = %s
            ORDER BY id DESC
        """, (admission_id,))
        documents = cursor.fetchall()
        document_rows, signatures = prepare_document_rows(documents)

        return render_template(
            "view.html",
            admission=admission,
            documents=documents,
            document_rows=document_rows,
            signatures=signatures,
            is_final=False,
            is_counsellor=True,
            counsellor_id=current_id,
            lock_enabled=True
        )

    except HTTPException:
        raise
    except Exception as e:
        safe_rollback(connection)
        app.logger.exception("COUNSELLOR APPLICATION VIEW ERROR")
        return f"Unable to open application: {str(e)}", 500
    finally:
        close_database(cursor, connection)


@app.route("/counsellor-lock-heartbeat/<int:admission_id>", methods=["POST"])
@counsellor_required
def counsellor_lock_heartbeat(admission_id):

    connection = cursor = None
    try:
        connection = get_connection()
        cursor = connection.cursor()
        cursor.execute(f"""
            SELECT id
            FROM {PENDING_TABLE}
            WHERE id = %s
              AND viewing_counsellor_id = %s
              AND application_status = 'Pending'
            LIMIT 1
        """, (admission_id, session.get("counsellor_id")))

        if not cursor.fetchone():
            return error_response("This application lock is no longer yours.", 409)

        cursor.execute(f"""
            UPDATE {PENDING_TABLE}
            SET viewing_since = NOW()
            WHERE id = %s AND viewing_counsellor_id = %s
        """, (admission_id, session.get("counsellor_id")))
        connection.commit()
        return jsonify({"success": True})

    except Exception:
        safe_rollback(connection)
        app.logger.exception("COUNSELLOR LOCK HEARTBEAT ERROR")
        return error_response("Unable to refresh application lock.", 500)

    finally:
        close_database(cursor, connection)


@app.route("/counsellor-lock-release/<int:admission_id>", methods=["POST"])
@counsellor_required
def counsellor_lock_release(admission_id):

    connection = cursor = None
    try:
        connection = get_connection()
        cursor = connection.cursor()
        cursor.execute(f"""
            UPDATE {PENDING_TABLE}
            SET viewing_counsellor_id = NULL,
                viewing_since = NULL
            WHERE id = %s AND viewing_counsellor_id = %s
        """, (admission_id, session.get("counsellor_id")))
        connection.commit()
        return jsonify({"success": True})

    except Exception:
        safe_rollback(connection)
        app.logger.exception("COUNSELLOR LOCK RELEASE ERROR")
        return error_response("Unable to release application lock.", 500)

    finally:
        close_database(cursor, connection)


# =====================================================
# 3. DASHBOARD
# =====================================================

@app.route("/dashboard")
def dashboard():

    if session.get("counsellor_id"):
        return redirect(url_for("counsellor_dashboard"))

    connection = cursor = None

    try:

        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(f"""
            SELECT *
            FROM {PENDING_TABLE}
            WHERE application_status = 'Pending'
            ORDER BY id DESC
        """)

        admissions = cursor.fetchall()

        cursor.execute("""
            SELECT
                apply_id,
                document_name,
                status,
                file_name,
                file_type,
                id AS document_id
            FROM document
            WHERE apply_id IS NOT NULL
            ORDER BY id DESC
        """)

        all_documents = cursor.fetchall()

        document_map = {}

        for doc in all_documents:

            document_map.setdefault(
                doc["apply_id"],
                []
            ).append(doc)

        documents_submitted = 0
        pending_documents = 0

        for admission in admissions:

            docs = document_map.get(
                admission["id"],
                []
            )

            missing = get_application_document_status(
                docs
            )

            admission["missing_documents"] = missing

            admission["document_count"] = len({
                d["document_name"]
                for d in docs
                if d["file_name"]
                and d["status"] == "Yes"
                and d["document_name"] in DOCUMENT_NAMES.values()
            })

            admission["uploaded_document_count"] = (
                admission["document_count"]
            )

            admission["documents_submitted"] = not missing

            if missing:
                pending_documents += 1
            else:
                documents_submitted += 1

            total = get_decimal(
                admission.get("total_fees")
            )

            paid = get_decimal(
                admission.get("amount_paid")
            )

            if total is not None and paid is not None:

                admission["amount_due"] = max(
                    total - paid,
                    Decimal("0.00")
                )

        return render_template(
            "dashboard.html",
            admissions=admissions,
            total_admissions=len(admissions),
            documents_submitted=documents_submitted,
            pending_documents=pending_documents
        )

    except Exception as e:

        app.logger.exception(
            "DASHBOARD LOADING ERROR"
        )

        return f"Dashboard Error: {str(e)}", 500

    finally:

        close_database(cursor, connection)


# =====================================================
# 4. VIEW PENDING APPLICATION
# =====================================================

@app.route("/admission-details/<int:admission_id>")
def admission_details(admission_id):

    if session.get("counsellor_id"):
        return redirect(url_for("counsellor_view", admission_id=admission_id))

    connection = cursor = None

    try:

        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(f"""
            SELECT *
            FROM {PENDING_TABLE}
            WHERE id = %s
            AND application_status = 'Pending'
        """, (admission_id,))

        admission = cursor.fetchone()

        if not admission:
            abort(404)

        total = get_decimal(
            admission.get("total_fees")
        )

        paid = get_decimal(
            admission.get("amount_paid")
        )

        if total is not None and paid is not None:

            admission["amount_due"] = max(
                total - paid,
                Decimal("0.00")
            )

        admission["form_data"] = parse_form_data(
            admission.get("form_data")
        )

        cursor.execute("""
            SELECT
                id,
                document_name,
                status,
                file_name,
                file_type,
                created_at
            FROM document
            WHERE apply_id = %s
            ORDER BY id DESC
        """, (admission_id,))

        documents = cursor.fetchall()

        document_rows, signatures = prepare_document_rows(
            documents
        )

        return render_template(
            "view.html",
            admission=admission,
            documents=documents,
            document_rows=document_rows,
            signatures=signatures,
            is_final=False
        )

    except HTTPException:
        raise

    except Exception as e:

        app.logger.exception(
            "APPLICATION DETAILS ERROR"
        )

        return f"Application Details Error: {str(e)}", 500

    finally:

        close_database(cursor, connection)


# =====================================================
# 5. APPROVE APPLICATION
# =====================================================

@app.route(
    "/approve-admission/<int:admission_id>",
    methods=["POST"]
)
def approve_admission(admission_id):
    current_counsellor = str(session.get("counsellor_id") or "").strip()
    if not current_counsellor:
        abort(403)

    connection = cursor = None
    try:
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)
        connection.start_transaction()

        cursor.execute(f"""
            SELECT *
            FROM {PENDING_TABLE}
            WHERE id = %s AND application_status = 'Pending'
            FOR UPDATE
        """, (admission_id,))
        application = cursor.fetchone()

        if not application:
            connection.rollback()
            return error_response(
                "Application not found or already processed.", 404
            )

        saved_form_data = parse_form_data(application.get("form_data"))
        last_counsellor_id = (
            application.get("last_pulled_counsellor_id")
            or application.get("viewing_counsellor_id")
            or saved_form_data.get("_last_pulled_counsellor_id")
        )
        last_counsellor_id = str(last_counsellor_id or "").strip()

        if last_counsellor_id.upper() != current_counsellor.upper():
            connection.rollback()
            return error_response(
                "You can approve only your own assigned student.", 403
            )

        last_counsellor_at = (
            application.get("last_pulled_at")
            or saved_form_data.get("_last_pulled_at")
            or datetime.now()
        )

        rec_id = application["rec_id"]

        cursor.execute("""
            SELECT id, document_name, status, file_name, file_type
            FROM document
            WHERE apply_id = %s
        """, (admission_id,))
        application_documents = cursor.fetchall()
        missing_documents = validate_application_documents(application_documents)

        if missing_documents:
            connection.rollback()
            return error_response(
                "Cannot approve. Missing documents: "
                + ", ".join(missing_documents), 400
            )

        cursor.execute(f"""
            SELECT id
            FROM {APPROVED_TABLE}
            WHERE UPPER(TRIM(rec_id)) = %s
            LIMIT 1
        """, (normalize_rec_id(rec_id),))
        if cursor.fetchone():
            connection.rollback()
            return error_response("This student is already admitted.", 409)

        student_id = generate_student_id(cursor)

        cursor.execute(f"""
            INSERT INTO {APPROVED_TABLE} (
                student_id, rec_id, candidate, guardian, department,
                admission_type, total_fees, amount_paid, amount_paid_date,
                amount_due, due_date, admission_mode, address,
                documents_pending, created_at, form_data,
                last_pulled_counsellor_id, last_pulled_at
            )
            VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s
            )
        """, (
            student_id,
            application["rec_id"],
            application["candidate"],
            application["guardian"],
            application["department"],
            application["admission_type"],
            application["total_fees"],
            application["amount_paid"],
            application.get("amount_paid_date"),
            application["amount_due"],
            application["due_date"],
            application["admission_mode"],
            application["address"],
            application.get("documents_pending"),
            application["created_at"],
            application.get("form_data"),
            last_counsellor_id,
            last_counsellor_at
        ))

        new_admission_id = cursor.lastrowid

        cursor.execute("""
            UPDATE document
            SET admission_id = %s, apply_id = NULL
            WHERE apply_id = %s
        """, (new_admission_id, admission_id))

        cursor.execute(
            f"DELETE FROM {PENDING_TABLE} WHERE id = %s",
            (admission_id,)
        )
        connection.commit()

        return redirect(
            url_for("final_admission_details", admission_id=new_admission_id),
            code=303
        )

    except Exception as e:
        safe_rollback(connection)
        app.logger.exception("ADMISSION APPROVAL ERROR")
        return error_response(str(e), 500)
    finally:
        close_database(cursor, connection)


# =====================================================
# 6. REJECT APPLICATION
# =====================================================

@app.route(
    "/reject-admission/<int:admission_id>",
    methods=["POST"]
)
def reject_admission(admission_id):
    current_counsellor = str(session.get("counsellor_id") or "").strip()
    if not current_counsellor:
        abort(403)

    reason = get_text(request.form, "rejection_reason")
    if not reason:
        return error_response("Please enter rejection reason.", 400)

    connection = cursor = None
    try:
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)
        connection.start_transaction()

        cursor.execute(f"""
            SELECT id, last_pulled_counsellor_id, viewing_counsellor_id,
                   form_data
            FROM {PENDING_TABLE}
            WHERE id = %s AND application_status = 'Pending'
            FOR UPDATE
        """, (admission_id,))
        application = cursor.fetchone()

        if not application:
            connection.rollback()
            return error_response(
                "Application not found or already processed.", 404
            )

        saved_form_data = parse_form_data(application.get("form_data"))
        assigned_id = (
            application.get("last_pulled_counsellor_id")
            or application.get("viewing_counsellor_id")
            or saved_form_data.get("_last_pulled_counsellor_id")
        )
        if str(assigned_id or "").strip().upper() != current_counsellor.upper():
            connection.rollback()
            return error_response(
                "You can reject only your own assigned student.", 403
            )

        cursor.execute(f"""
            UPDATE {PENDING_TABLE}
            SET application_status = 'Rejected',
                rejection_reason = %s
            WHERE id = %s
        """, (reason, admission_id))
        connection.commit()
        return redirect(url_for("counsellor_dashboard"), code=303)

    except Exception as e:
        safe_rollback(connection)
        app.logger.exception("APPLICATION REJECTION ERROR")
        return error_response(str(e), 500)
    finally:
        close_database(cursor, connection)


# =====================================================
# 7. FINAL ADMISSIONS
# =====================================================

@app.route("/final-admissions")
def final_admissions():
    is_counsellor = bool(session.get("counsellor_id"))
    show_counsellor = not is_counsellor
    department = get_text(request.args, "department")
    selected_counsellor = get_text(request.args, "counsellor_id")

    connection = cursor = None
    try:
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(f"""
            SELECT DISTINCT department
            FROM {APPROVED_TABLE}
            WHERE department IS NOT NULL AND TRIM(department) <> ''
            ORDER BY department
        """)
        departments = [row["department"] for row in cursor.fetchall()]

        if is_counsellor:
            sql = f"""
                SELECT a.*
                FROM {APPROVED_TABLE} a
                WHERE a.last_pulled_counsellor_id = %s
            """
            params = [session.get("counsellor_id")]
            if department:
                sql += " AND a.department = %s"
                params.append(department)
            sql += " ORDER BY a.id DESC"
            cursor.execute(sql, tuple(params))
            admissions = cursor.fetchall()
            for row in admissions:
                row.pop("last_pulled_counsellor_id", None)
                row.pop("last_pulled_at", None)
            counsellors = []
            selected_counsellor = ""
        else:
            sql = f"""
                SELECT a.*,
                       COALESCE(c.name, 'Not Assigned') AS last_pulled_counsellor_name
                FROM {APPROVED_TABLE} a
                LEFT JOIN counsellors c
                  ON c.counsellor_id = a.last_pulled_counsellor_id
                WHERE 1=1
            """
            params = []
            if department:
                sql += " AND a.department = %s"
                params.append(department)
            if selected_counsellor:
                sql += " AND a.last_pulled_counsellor_id = %s"
                params.append(selected_counsellor)
            sql += " ORDER BY a.id DESC"
            cursor.execute(sql, tuple(params))
            admissions = cursor.fetchall()

            cursor.execute("""
                SELECT counsellor_id, name
                FROM counsellors
                WHERE is_active = 1
                ORDER BY name
            """)
            counsellors = cursor.fetchall()

        return render_template(
            "final_admissions.html",
            admissions=admissions,
            show_counsellor=show_counsellor,
            departments=departments,
            counsellors=counsellors,
            department=department,
            selected_counsellor=selected_counsellor
        )

    except Exception as e:
        app.logger.exception("FINAL ADMISSION ERROR")
        return f"Final Admission Error: {str(e)}", 500
    finally:
        close_database(cursor, connection)


# =====================================================
# 8. FINAL ADMISSION DETAILS
# =====================================================

@app.route(
    "/final-admission-details/<int:admission_id>"
)
def final_admission_details(admission_id):
    connection = cursor = None
    try:
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        if session.get("counsellor_id"):
            cursor.execute(f"""
                SELECT *
                FROM {APPROVED_TABLE}
                WHERE id = %s AND last_pulled_counsellor_id = %s
            """, (admission_id, session.get("counsellor_id")))
        else:
            cursor.execute(f"""
                SELECT *
                FROM {APPROVED_TABLE}
                WHERE id = %s
            """, (admission_id,))

        admission = cursor.fetchone()
        if not admission:
            abort(404)

        admission["form_data"] = parse_form_data(admission.get("form_data"))
        if session.get("counsellor_id"):
            admission.pop("last_pulled_counsellor_id", None)
            admission.pop("last_pulled_at", None)

        cursor.execute("""
            SELECT id, document_name, status, file_name, file_type, created_at
            FROM document
            WHERE admission_id = %s
            ORDER BY id DESC
        """, (admission_id,))
        documents = cursor.fetchall()
        document_rows, signatures = prepare_document_rows(documents)

        return render_template(
            "view.html",
            admission=admission,
            documents=documents,
            document_rows=document_rows,
            signatures=signatures,
            is_final=True,
            is_counsellor=bool(session.get("counsellor_id"))
        )

    except HTTPException:
        raise
    except Exception as e:
        app.logger.exception("FINAL ADMISSION DETAILS ERROR")
        return f"Admission Details Error: {str(e)}", 500
    finally:
        close_database(cursor, connection)


# =====================================================
# 9. OPEN DOCUMENT
# =====================================================

@app.route("/document/<int:document_id>")
def view_document(document_id):

    connection = cursor = None

    try:

        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                file_name,
                file_type,
                file_data,
                apply_id,
                admission_id
            FROM document
            WHERE id = %s
        """, (document_id,))

        document = cursor.fetchone()

        if not document or not document["file_data"]:
            abort(404)

        if session.get("counsellor_id"):
            if document.get("apply_id"):
                cursor.execute(f"""
                    SELECT id
                    FROM {PENDING_TABLE}
                    WHERE id = %s
                      AND viewing_counsellor_id = %s
                      AND last_pulled_counsellor_id = %s
                      AND application_status = 'Pending'
                      AND viewing_since >= DATE_SUB(NOW(), INTERVAL 3 MINUTE)
                    LIMIT 1
                """, (
                    document["apply_id"],
                    session["counsellor_id"],
                    session["counsellor_id"]
                ))
            elif document.get("admission_id"):
                cursor.execute(f"""
                    SELECT id
                    FROM {APPROVED_TABLE}
                    WHERE id = %s AND last_pulled_counsellor_id = %s
                    LIMIT 1
                """, (document["admission_id"], session["counsellor_id"]))
            else:
                abort(403)
            if not cursor.fetchone():
                abort(403)

        filename = secure_filename(
            document["file_name"] or "document"
        )

        mime_type = (
            document["file_type"]
            or "application/octet-stream"
        )

        return send_file(
            BytesIO(document["file_data"]),
            mimetype=mime_type,
            download_name=filename,
            as_attachment=False
        )

    except HTTPException:
        raise

    except Exception as e:

        app.logger.exception(
            "DOCUMENT VIEW ERROR"
        )

        return f"Document Error: {str(e)}", 500

    finally:

        close_database(cursor, connection)
# =====================================================
# 9.1 DOWNLOAD DOCUMENT
# =====================================================

@app.route("/download-document/<int:document_id>")
def download_document(document_id):

    connection = cursor = None

    try:

        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                file_name,
                file_type,
                file_data,
                apply_id,
                admission_id
            FROM document
            WHERE id = %s
        """, (document_id,))

        document = cursor.fetchone()

        if not document or not document["file_data"]:
            abort(404)

        # COUNSELLOR ACCESS CHECK
        if session.get("counsellor_id"):

            if document.get("apply_id"):

                cursor.execute(f"""
                    SELECT id
                    FROM {PENDING_TABLE}
                    WHERE id = %s
                      AND viewing_counsellor_id = %s
                      AND last_pulled_counsellor_id = %s
                      AND application_status = 'Pending'
                      AND viewing_since >= DATE_SUB(
                          NOW(), INTERVAL 3 MINUTE
                      )
                    LIMIT 1
                """, (
                    document["apply_id"],
                    session["counsellor_id"],
                    session["counsellor_id"]
                ))

            elif document.get("admission_id"):

                cursor.execute(f"""
                    SELECT id
                    FROM {APPROVED_TABLE}
                    WHERE id = %s
                      AND last_pulled_counsellor_id = %s
                    LIMIT 1
                """, (
                    document["admission_id"],
                    session["counsellor_id"]
                ))

            else:
                abort(403)

            if not cursor.fetchone():
                abort(403)

        filename = secure_filename(
            document["file_name"] or "document"
        )

        mime_type = (
            document["file_type"]
            or "application/octet-stream"
        )

        return send_file(
            BytesIO(document["file_data"]),
            mimetype=mime_type,
            download_name=filename,
            as_attachment=True
        )

    except HTTPException:
        raise

    except Exception:

        app.logger.exception(
            "DOCUMENT DOWNLOAD ERROR"
        )

        return "Document Download Error", 500

    finally:

        close_database(cursor, connection)

# =====================================================
# 10. CHECK ADMISSION STATUS
# =====================================================

@app.route(
    "/check-status",
    methods=["GET", "POST"]
)
def check_admission_status():

    status = None
    rec_id = ""
    error = ""
    rejection_reason = ""
    student_id = ""

    if request.method == "POST":

        rec_id = normalize_rec_id(
            get_text(request.form, "rec_id")
        )

        if not rec_id:

            error = "Please enter your Recommendation ID."

        else:

            connection = cursor = None

            try:

                connection = get_connection()
                cursor = connection.cursor(dictionary=True)

                cursor.execute(f"""
                    SELECT id, student_id
                    FROM {APPROVED_TABLE}
                    WHERE UPPER(TRIM(rec_id)) = %s
                    LIMIT 1
                """, (rec_id,))

                approved = cursor.fetchone()

                if approved:

                    status = "approved"
                    student_id = approved.get("student_id") or ""

                else:

                    cursor.execute(f"""
                        SELECT
                            id,
                            application_status,
                            rejection_reason
                        FROM {PENDING_TABLE}
                        WHERE UPPER(TRIM(rec_id)) = %s
                        LIMIT 1
                    """, (rec_id,))

                    pending = cursor.fetchone()

                    if pending:

                        if pending["application_status"] == "Rejected":

                            status = "rejected"

                            rejection_reason = (
                                pending["rejection_reason"] or ""
                            )

                        else:

                            status = "pending"

                    else:

                        status = "not_found"

            except Exception:

                app.logger.exception(
                    "ADMISSION STATUS CHECK ERROR"
                )

                error = (
                    "Unable to check status. Please try again later."
                )

            finally:

                close_database(cursor, connection)

    return render_template(
        "check_status.html",
        status=status,
        rec_id=rec_id,
        error=error,
        rejection_reason=rejection_reason,
        student_id=student_id,
        admission_url=(url_for("admission", rec_id=rec_id) if status == "approved" else "")
    )


# =====================================================
# ERROR HANDLERS
# =====================================================

@app.errorhandler(413)
def file_too_large(error):

    return jsonify({
        "success": False,
        "message": (
            "Total uploaded files exceed the 50 MB limit."
        )
    }), 413


@app.errorhandler(404)
def page_not_found(error):

    return "Requested page or document was not found.", 404


# =====================================================
#9 FEE PAYMENT - FETCH STUDENT DETAILS
# Fetch from apply_student_details table
# =====================================================

@app.route("/get-fee-details", methods=["POST"])
def get_fee_details():

    data = request.get_json(silent=True) or {}

    rec_id = normalize_rec_id(data.get("rec_id", ""))

    if not rec_id:
        return error_response("Please enter Recommendation ID")

    connection = get_connection()
    cursor = connection.cursor(dictionary=True)

    try:
        cursor.execute("""
            SELECT
                id,
                rec_id,
                candidate,
                guardian,
                department,
                admission_type,
                total_fees,
                amount_paid,
                amount_due,
                due_date
            FROM apply_student_details
            WHERE UPPER(TRIM(rec_id)) = %s
            LIMIT 1
        """, (rec_id,))

        student = cursor.fetchone()

        if not student:
            return error_response(
                "Student not found. Please check your Rec ID."
            )

        # Convert database NULL values to safe defaults
        student["total_fees"] = float(
            student["total_fees"] or 0
        )

        student["amount_paid"] = float(
            student["amount_paid"] or 0
        )

        if student["amount_due"] is None:
            student["amount_due"] = (
                student["total_fees"] -
                student["amount_paid"]
            )

        student["amount_due"] = float(
            student["amount_due"]
        )

        # Match the field names used by fees.html
        student["name"] = student.get("candidate") or ""

        return jsonify({
            "success": True,
            "student": student
        })

    except Exception as e:
        print("Fee search error:", e)

        return error_response(
            "Database error while searching student.",
            500
        )

    finally:
        close_database(cursor, connection)



# =====================================================
# RUN APPLICATION
# =====================================================

if __name__ == "__main__":

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=True
    )
