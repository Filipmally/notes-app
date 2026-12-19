#!/usr/bin/env python3
"""Notes - a deliberately small Flask app used as the workload for the stack.

Features: registration/login (hashed passwords), per-user notes (authorization),
admin page (role check), Redis cache + login rate limit, /health, /metrics.
"""
import json
import os
import re
import secrets
import sys
import time

import psycopg2
import psycopg2.extras
import redis
from flask import (Flask, Response, abort, g, jsonify, redirect,
                   render_template, request, session, url_for)
from jinja2 import DictLoader
from prometheus_client import (CONTENT_TYPE_LATEST, Counter, Histogram,
                               generate_latest)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash



def secret(name, default=None):
    """Read a setting from NAME_FILE (Docker/Compose secret) or from NAME."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    return os.environ.get(name, default)


DB = dict(
    host=os.environ.get("DB_HOST", "postgres"),
    dbname=os.environ.get("DB_NAME", "notes"),
    user=os.environ.get("DB_USER", "notes"),
    password=secret("DB_PASSWORD", ""),
    connect_timeout=3,
)
r = redis.Redis(host=os.environ.get("REDIS_HOST", "redis"), port=6379,
                password=secret("REDIS_PASSWORD"),
                decode_responses=True, socket_timeout=2,
                socket_connect_timeout=2)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=secret("SECRET_KEY"),
    SESSION_COOKIE_SECURE=True,      # cookie only sent over HTTPS
    SESSION_COOKIE_HTTPONLY=True,    # not readable from JavaScript
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=3600,
    MAX_CONTENT_LENGTH=16 * 1024,
)

# Traefik is the only proxy in front of us: trust exactly one hop of X-Forwarded-*
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# ---------------------------------------------------------------- metrics
REQS = Counter("notes_http_requests_total", "HTTP requests",
               ["endpoint", "method", "status"])
LAT = Histogram("notes_request_seconds", "Request latency", ["endpoint"])
CACHE = Counter("notes_cache_total", "Redis cache lookups", ["result"])
LOGINS = Counter("notes_logins_total", "Login attempts", ["result"])

# -------------------------------------------------------------- templates
TEMPLATES = {
    "base.html": """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Notes</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#222}
 nav{display:flex;gap:1rem;align-items:center;border-bottom:1px solid #ddd;padding-bottom:.5rem;margin-bottom:1rem}
 nav form{margin:0 0 0 auto} input,textarea,button{font:inherit;padding:.4rem;margin:.2rem 0}
 textarea,input{width:100%;box-sizing:border-box} button{cursor:pointer}
 .err{color:#b00020} li{margin:.6rem 0} small{color:#666} table{border-collapse:collapse;width:100%}
 td,th{border-bottom:1px solid #eee;padding:.3rem;text-align:left}
</style></head><body>
<nav><b>Notes</b>
{% if session.uid %}
 <a href="{{ url_for('notes') }}">My notes</a>
 {% if session.admin %}<a href="{{ url_for('admin') }}">Admin</a>{% endif %}
 <form method="post" action="{{ url_for('logout') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
 <small>{{ session.username }}</small> <button>Log out</button></form>
{% else %}
 <a href="{{ url_for('login') }}">Log in</a><a href="{{ url_for('register') }}">Register</a>
{% endif %}</nav>
{% block body %}{% endblock %}
</body></html>""",
    "login.html": """{% extends "base.html" %}{% block body %}
<h2>Log in</h2>{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="username" placeholder="username" required autofocus>
<input name="password" type="password" placeholder="password" required>
<button>Log in</button></form>{% endblock %}""",
    "register.html": """{% extends "base.html" %}{% block body %}
<h2>Register</h2>{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="username" placeholder="username (3-32 letters, digits, _)" required>
<input name="password" type="password" placeholder="password (min 8 chars)" required minlength="8">
<button>Create account</button></form>{% endblock %}""",
    "notes.html": """{% extends "base.html" %}{% block body %}
<h2>My notes</h2>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<textarea name="body" rows="3" maxlength="1000" placeholder="Write a note..." required></textarea>
<button>Add note</button></form>
<ul>{% for n in notes %}<li>{{ n.body }}<br><small>{{ n.created }}</small>
<form method="post" action="{{ url_for('delete_note', note_id=n.id) }}" style="display:inline">
<input type="hidden" name="csrf" value="{{ csrf }}"><button>delete</button></form></li>
{% else %}<li><small>No notes yet.</small></li>{% endfor %}</ul>{% endblock %}""",
    "admin.html": """{% extends "base.html" %}{% block body %}
<h2>Users</h2><table><tr><th>id</th><th>user</th><th>admin</th><th>notes</th><th>created</th></tr>
{% for u in users %}<tr><td>{{ u.id }}</td><td>{{ u.username }}</td><td>{{ u.is_admin }}</td>
<td>{{ u.notes }}</td><td>{{ u.created }}</td></tr>{% endfor %}</table>{% endblock %}""",
}
app.jinja_env.loader = DictLoader(TEMPLATES)


# ---------------------------------------------------------------- helpers
def db():
    if "db" not in g:
        g.db = psycopg2.connect(**DB)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def query(sql, args=(), one=False):
    conn = db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, args)
            rows = cur.fetchall() if cur.description else []
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return (rows[0] if rows else None) if one else rows


def too_many_logins(ip):
    """Max 10 login attempts per IP per 5 minutes (counter lives in Redis)."""
    try:
        key = f"login:{ip}"
        n = r.incr(key)
        if n == 1:
            r.expire(key, 300)
        return n > 10
    except redis.RedisError:
        return False


def cached_notes(uid):
    key = f"notes:{uid}"
    try:
        hit = r.get(key)
        if hit is not None:
            CACHE.labels("hit").inc()
            return json.loads(hit)
    except redis.RedisError:
        pass
    CACHE.labels("miss").inc()
    rows = [dict(x) for x in query(
        "SELECT id, body, to_char(created_at,'YYYY-MM-DD HH24:MI') AS created "
        "FROM notes WHERE user_id=%s ORDER BY id DESC", (uid,))]
    try:
        r.setex(key, 60, json.dumps(rows))
    except redis.RedisError:
        pass
    return rows


def invalidate(uid):
    try:
        r.delete(f"notes:{uid}")
    except redis.RedisError:
        pass


def login_required(fn):
    def wrapper(*a, **kw):
        if "uid" not in session:
            return redirect(url_for("login"))
        return fn(*a, **kw)
    wrapper.__name__ = fn.__name__
    return wrapper


def admin_required(fn):
    @login_required
    def wrapper(*a, **kw):
        if not session.get("admin"):
            abort(403)
        return fn(*a, **kw)
    wrapper.__name__ = fn.__name__
    return wrapper


@app.context_processor
def inject_csrf():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"]}


@app.before_request
def before():
    g.t0 = time.perf_counter()
    if request.method == "POST":
        sent = request.form.get("csrf", "").encode()
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "").encode()):
            abort(400, "bad CSRF token")


@app.after_request
def after(resp):
    ep = request.endpoint or "unknown"
    if ep != "metrics":
        REQS.labels(ep, request.method, str(resp.status_code)).inc()
        LAT.labels(ep).observe(time.perf_counter() - g.t0)
    return resp


# ----------------------------------------------------------------- routes
@app.route("/")
def index():
    return redirect(url_for("notes" if "uid" in session else "login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        ip = request.remote_addr  # real client IP thanks to ProxyFix
        if too_many_logins(ip):
            LOGINS.labels("blocked").inc()
            return render_template("login.html",
                                   error="Too many attempts, try again later."), 429
        user = query("SELECT * FROM users WHERE username=%s",
                     (request.form.get("username", "").strip(),), one=True)
        if user and check_password_hash(user["pw_hash"], request.form.get("password", "")):
            session.clear()   # new session on login (prevents fixation)
            session.update(uid=user["id"], username=user["username"],
                           admin=user["is_admin"], csrf=secrets.token_hex(16))
            session.permanent = True
            LOGINS.labels("ok").inc()
            return redirect(url_for("notes"))
        LOGINS.labels("fail").inc()
        error = "Invalid username or password."
    return render_template("login.html", error=error)


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    if request.method == "POST":
        name = request.form.get("username", "").strip()
        pw = request.form.get("password", "")
        if not re.fullmatch(r"[A-Za-z0-9_]{3,32}", name):
            error = "Username must be 3-32 letters, digits or underscores."
        elif len(pw) < 8:
            error = "Password must have at least 8 characters."
        else:
            try:
                query("INSERT INTO users (username, pw_hash) VALUES (%s, %s)",
                      (name, generate_password_hash(pw)))
                return redirect(url_for("login"))
            except psycopg2.errors.UniqueViolation:
                error = "Username already taken."
    return render_template("register.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/notes", methods=["GET", "POST"])
@login_required
def notes():
    uid = session["uid"]
    if request.method == "POST":
        body = request.form.get("body", "").strip()
        if 0 < len(body) <= 1000:
            query("INSERT INTO notes (user_id, body) VALUES (%s, %s)", (uid, body))
            invalidate(uid)
        return redirect(url_for("notes"))
    return render_template("notes.html", notes=cached_notes(uid))


@app.route("/notes/<int:note_id>/delete", methods=["POST"])
@login_required
def delete_note(note_id):
    # authorization: a user can only delete their own notes
    query("DELETE FROM notes WHERE id=%s AND user_id=%s", (note_id, session["uid"]))
    invalidate(session["uid"])
    return redirect(url_for("notes"))


@app.route("/admin")
@admin_required
def admin():
    users = query("SELECT u.id, u.username, u.is_admin, u.created_at::date AS created, "
                  "count(n.id) AS notes FROM users u LEFT JOIN notes n ON n.user_id=u.id "
                  "GROUP BY u.id ORDER BY u.id")
    return render_template("admin.html", users=users)


@app.route("/health")
def health():
    status = {"db": False, "redis": False}
    try:
        query("SELECT 1")
        status["db"] = True
    except Exception:
        pass
    try:
        status["redis"] = bool(r.ping())
    except redis.RedisError:
        pass
    ok = all(status.values())
    return jsonify(status="ok" if ok else "degraded", **status), (200 if ok else 503)


@app.route("/metrics")
def metrics():
    # Traefik has no route for this path (404 publicly); Prometheus scrapes app:8000 on the internal network
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


# -------------------------------------------------------------------- CLI
def create_admin():
    """Idempotent: create or reset the 'admin' user (password from secret)."""
    conn = psycopg2.connect(**DB)
    with conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (username, pw_hash, is_admin) VALUES ('admin', %s, true) "
            "ON CONFLICT (username) DO UPDATE SET pw_hash=EXCLUDED.pw_hash, is_admin=true",
            (generate_password_hash(secret("APP_ADMIN_PASSWORD")),))
    conn.close()


def init_db():
    """Idempotent: apply schema.sql, then create/reset the admin user."""
    schema = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
    conn = psycopg2.connect(**DB)
    with conn, conn.cursor() as cur:
        with open(schema, encoding="utf-8") as fh:
            cur.execute(fh.read())
    conn.close()
    create_admin()
    print("database initialised")


if __name__ == "__main__":
    if sys.argv[1:] == ["init"]:
        init_db()
    elif sys.argv[1:] == ["create-admin"]:
        create_admin()
    else:
        sys.exit("usage: app.py init | create-admin")
