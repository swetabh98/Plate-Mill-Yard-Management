import yard_pg_db as sqlite3
import threading

_ADMIN_SCHEMA_READY = False
_ADMIN_SCHEMA_LOCK = threading.Lock()
from flask import request, jsonify, render_template, session, redirect, url_for
from werkzeug.security import generate_password_hash

def init_admin(db):
    """Upgrades the users table and creates the hardcoded admin."""
    global _ADMIN_SCHEMA_READY
    if not _ADMIN_SCHEMA_READY:
        with _ADMIN_SCHEMA_LOCK:
            if not _ADMIN_SCHEMA_READY:
                db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BIGINT DEFAULT 0")
                db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_approved BIGINT DEFAULT 0")
                db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS time_spent BIGINT DEFAULT 0")
                db.commit()
                _ADMIN_SCHEMA_READY = True

    admin_email = "swetabh.sinha@jindalsteel.in"
    admin = db.execute("SELECT * FROM users WHERE email=?", (admin_email,)).fetchone()
    if not admin:
        db.execute(
            "INSERT INTO users (name, email, password_hash, is_admin, is_approved) VALUES (?, ?, ?, 1, 1)",
            ("Swetabh Sinha (Admin)", admin_email, generate_password_hash("CAC2025"))
        )
        db.commit()
    elif not admin["is_admin"] or not admin["is_approved"]:
        db.execute("UPDATE users SET is_admin=1, is_approved=1 WHERE email=?", (admin_email,))
        db.commit()

def register_admin_routes(app, get_db_func):
    @app.get('/admin')
    def admin_dashboard():
        if not session.get('is_admin'):
            return redirect(url_for('dashboard'))
        db = get_db_func()
        pending = db.execute("SELECT id, name, email, created_at FROM users WHERE is_approved=0").fetchall()
        approved = db.execute("SELECT id, name, email, time_spent, is_admin, created_at FROM users WHERE is_approved=1").fetchall()
        return render_template('admin.html', pending=[dict(p) for p in pending], approved=[dict(a) for a in approved])

    @app.post('/admin/approve/<int:user_id>')
    def approve_user(user_id):
        if not session.get('is_admin'): return jsonify({"error": "Unauthorized"}), 403
        db = get_db_func()
        db.execute("UPDATE users SET is_approved=1 WHERE id=?", (user_id,))
        db.commit()
        return jsonify({"ok": True})

    @app.post('/admin/reject/<int:user_id>')
    def reject_user(user_id):
        if not session.get('is_admin'): return jsonify({"error": "Unauthorized"}), 403
        db = get_db_func()
        db.execute("DELETE FROM users WHERE id=?", (user_id,))
        db.commit()
        return jsonify({"ok": True})

    @app.post('/api/track_time')
    def track_time():
        # Legacy endpoint: retained for old clients, but must not manufacture
        # 30 seconds of usage whenever a page happens to be open.
        # Historical auth.users.time_spent remains untouched.
        return jsonify({"ok": True, "legacy_counter_disabled": True})