import os
from datetime import date
from pathlib import Path

from functools import wraps

from flask import Flask, abort, jsonify, render_template, request, session
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.exceptions import HTTPException

from ai import register_ai_routes
from models import STATUSES, Job, StatusHistory, User, db


# <project root>/instance/jobs.db  - same place no matter which folder you start Flask from.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_FILE = PROJECT_ROOT / "instance" / "jobs.db"

SORT_FIELDS = {
    "company": Job.company,
    "role": Job.role,
    "status": Job.status,
    "deadline": Job.deadline,
    "created_at": Job.created_at,
}


def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        DEFAULT_DB_FILE.parent.mkdir(exist_ok=True)
        return f"sqlite:///{DEFAULT_DB_FILE.as_posix()}"
    # Some hosts still hand out the old "postgres://" scheme.
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return url


def create_app(test_config=None):
    app = Flask(__name__)
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    if test_config:
        app.config.update(test_config)
    if "SQLALCHEMY_DATABASE_URI" not in app.config:
        app.config["SQLALCHEMY_DATABASE_URI"] = database_url()

    db.init_app(app)
    with app.app_context():
        db.create_all()

    # Flask pre-defines SECRET_KEY as None, so setdefault() would not work here.
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
        if not app.debug and not app.testing and "SECRET_KEY" not in os.environ:
            app.logger.warning("SECRET_KEY is not set - using an insecure development key.")
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    # Set SESSION_COOKIE_SECURE=1 when serving over HTTPS (production).
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE") == "1"

    register_auth_routes(app)
    register_routes(app)
    register_ai_routes(app, login_required, get_own_job_or_404)
    register_error_handlers(app)
    return app


# ---------------------------------------------------------------- validation

def _clean_text(data, field, max_len, required, errors):
    """Return a trimmed string (or None) and record any validation error."""
    if field not in data:
        if required:
            errors[field] = "is required"
        return None
    value = data[field]
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            errors[field] = "cannot be blank"
        return None
    if not isinstance(value, str):
        errors[field] = "must be text"
        return None
    value = value.strip()
    if len(value) > max_len:
        errors[field] = f"must be at most {max_len} characters"
        return None
    return value


def _clean_date(data, field, errors):
    value = data.get(field)
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        errors[field] = "must be a date in YYYY-MM-DD format"
        return None


def validate_job(data, partial=False):
    """Validate a job payload. Returns (clean_fields, errors).

    partial=True (PATCH): only fields that were sent are validated.
    partial=False (POST/PUT): company, role and status are required.
    """
    errors = {}
    clean = {}

    for field, max_len in (("company", 100), ("role", 100)):
        if not partial or field in data:
            value = _clean_text(data, field, max_len, True, errors)
            if field not in errors:
                clean[field] = value

    if not partial or "status" in data:
        status = data.get("status")
        if status is None:
            errors["status"] = "is required"
        elif status not in STATUSES:
            errors["status"] = "must be one of: " + ", ".join(STATUSES)
        else:
            clean["status"] = status

    for field, max_len in (("location", 100), ("url", 500), ("notes", 2000)):
        if not partial or field in data:
            value = _clean_text(data, field, max_len, False, errors)
            if field not in errors:
                clean[field] = value

    if clean.get("url") and not clean["url"].lower().startswith(("http://", "https://")):
        errors["url"] = "must start with http:// or https://"

    if not partial or "deadline" in data:
        deadline = _clean_date(data, "deadline", errors)
        if "deadline" not in errors:
            clean["deadline"] = deadline

    return clean, errors


def read_json_object():
    """Return the request body as a dict, or None if it is missing/invalid."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def bad_request(errors=None, message="Validation failed"):
    body = {"error": message}
    if errors:
        body["details"] = errors
    return jsonify(body), 400


def commit_or_500():
    """Commit the session; roll back and return a JSON error if it fails."""
    try:
        db.session.commit()
        return None
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Database error, nothing was saved"}), 500


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "Login required"}), 401
        return view(*args, **kwargs)
    return wrapped


def get_own_job_or_404(job_id):
    """Someone else's job looks exactly like a missing job (404) - no information leak."""
    job = db.session.get(Job, job_id)
    if job is None or job.user_id != session["user_id"]:
        abort(404, description="Job not found")
    return job


def validate_credentials(data):
    errors = {}
    email = data.get("email")
    password = data.get("password")

    if not isinstance(email, str) or not email.strip():
        errors["email"] = "is required"
    else:
        email = email.strip().lower()
        if len(email) > 255 or "@" not in email or "." not in email.split("@")[-1]:
            errors["email"] = "must be a valid email address"

    if not isinstance(password, str) or not password:
        errors["password"] = "is required"
    elif len(password) < 8:
        errors["password"] = "must be at least 8 characters"
    elif len(password) > 128:
        errors["password"] = "must be at most 128 characters"

    return email, password, errors


def register_auth_routes(app):
    @app.post("/api/register")
    def register():
        data = read_json_object()
        if data is None:
            return bad_request(message="A JSON object body is required")

        email, password, errors = validate_credentials(data)
        if errors:
            return bad_request(errors)

        if db.session.scalar(db.select(User).where(User.email == email)):
            return jsonify({"error": "Email already registered"}), 409

        is_first_user = db.session.scalar(db.select(func.count(User.id))) == 0
        user = User(email=email)
        user.set_password(password)
        db.session.add(user)

        try:
            db.session.flush()
            if is_first_user:
                # Account varaadhukku munnadi save aana jobs, first user-oda aagum.
                db.session.execute(
                    db.update(Job).where(Job.user_id.is_(None)).values(user_id=user.id)
                )
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"error": "Email already registered"}), 409
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"error": "Database error, nothing was saved"}), 500

        session.clear()
        session["user_id"] = user.id
        return jsonify({"email": user.email}), 201

    @app.post("/api/login")
    def login():
        data = read_json_object()
        if data is None:
            return bad_request(message="A JSON object body is required")

        email = str(data.get("email", "")).strip().lower()
        password = data.get("password")
        user = db.session.scalar(db.select(User).where(User.email == email))

        # Email illaadhadhukkum, thappu password-kkum ore message.
        if user is None or not isinstance(password, str) or not user.check_password(password):
            return jsonify({"error": "Invalid email or password"}), 401

        session.clear()
        session["user_id"] = user.id
        return jsonify({"email": user.email})

    @app.post("/api/logout")
    def logout():
        session.clear()
        return jsonify({"message": "Logged out"})

    @app.get("/api/me")
    @login_required
    def me():
        user = db.session.get(User, session["user_id"])
        if user is None:
            session.clear()
            return jsonify({"error": "Login required"}), 401
        return jsonify({"email": user.email})


# -------------------------------------------------------------------- routes

def register_routes(app):
    @app.route("/")
    def home():
        return render_template("index.html")

    @app.get("/api/jobs")
    @login_required
    def list_jobs():
        query = db.select(Job).where(Job.user_id == session["user_id"])

        status = request.args.get("status", "").strip()
        if status:
            if status not in STATUSES:
                return bad_request({"status": "unknown status filter"})
            query = query.where(Job.status == status)

        search = request.args.get("q", "").strip()
        if search:
            like = f"%{search}%"
            query = query.where(or_(Job.company.ilike(like), Job.role.ilike(like)))

        sort = request.args.get("sort", "created_at")
        if sort not in SORT_FIELDS:
            return bad_request({"sort": "must be one of: " + ", ".join(SORT_FIELDS)})
        column = SORT_FIELDS[sort]
        descending = request.args.get("order", "desc").lower() != "asc"
        query = query.order_by(column.desc() if descending else column.asc(), Job.id.desc())

        jobs = db.session.scalars(query).all()
        return jsonify([job.to_dict() for job in jobs])

    @app.post("/api/jobs")
    @login_required
    def create_job():
        data = read_json_object()
        if data is None:
            return bad_request(message="A JSON object body is required")

        clean, errors = validate_job(data)
        if errors:
            return bad_request(errors)

        job = Job(user_id=session["user_id"], **clean)
        job.history.append(StatusHistory(from_status=None, to_status=job.status))
        db.session.add(job)
        failure = commit_or_500()
        if failure:
            return failure
        return jsonify({"message": "Job application created", "job": job.to_dict()}), 201

    @app.get("/api/jobs/<int:job_id>")
    @login_required
    def get_job(job_id):
        job = get_own_job_or_404(job_id)
        return jsonify(job.to_dict(include_history=True))

    def update_job(job_id, partial):
        job = get_own_job_or_404(job_id)
        data = read_json_object()
        if data is None:
            return bad_request(message="A JSON object body is required")

        clean, errors = validate_job(data, partial=partial)
        if errors:
            return bad_request(errors)

        new_status = clean.pop("status", None)
        for field, value in clean.items():
            setattr(job, field, value)
        if new_status is not None:
            job.set_status(new_status)

        failure = commit_or_500()
        if failure:
            return failure
        return jsonify({"message": "Job updated successfully", "job": job.to_dict()})

    @app.patch("/api/jobs/<int:job_id>")
    @login_required
    def patch_job(job_id):
        return update_job(job_id, partial=True)

    @app.put("/api/jobs/<int:job_id>")
    @login_required
    def replace_job(job_id):
        return update_job(job_id, partial=False)

    @app.delete("/api/jobs/<int:job_id>")
    @login_required
    def delete_job(job_id):
        job = get_own_job_or_404(job_id)
        db.session.delete(job)
        failure = commit_or_500()
        if failure:
            return failure
        return jsonify({"message": "Job deleted successfully"})

    @app.get("/api/stats")
    @login_required
    def stats():
        rows = db.session.execute(
            db.select(Job.status, func.count(Job.id))
            .where(Job.user_id == session["user_id"])
            .group_by(Job.status)
        ).all()
        by_status = {status: 0 for status in STATUSES}
        by_status.update({status: count for status, count in rows})
        return jsonify({"total": sum(by_status.values()), "by_status": by_status})


# ------------------------------------------------------------ error handling

def register_error_handlers(app):
    @app.errorhandler(HTTPException)
    def handle_http_error(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": error.description}), error.code
        return error

    @app.errorhandler(Exception)
    def handle_unexpected_error(error):
        db.session.rollback()
        app.logger.exception("Unhandled error")
        if request.path.startswith("/api/"):
            return jsonify({"error": "Internal server error"}), 500
        return "Internal server error", 500


if __name__ == "__main__":
    # Debug is OFF unless you ask for it:  set FLASK_DEBUG=1
    create_app().run(debug=os.environ.get("FLASK_DEBUG") == "1")
