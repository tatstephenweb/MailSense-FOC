from dotenv import load_dotenv
from flask import jsonify, request
from functools import wraps
from datetime import timedelta, datetime
load_dotenv()
import authenticate  # Import authentication module
from authenticate import app, Flask, url_for, session, render_template, redirect, oauth
import db_handler
from crypto import decrypt_text
from decoding_email import initialize_sync
from tasks_runner import start_watch
from db_handler import get_users, get_complaints, save_reply, get_stats, get_departments_for_admin
import re
import os
import hmac
from functools import wraps
from flask import session, redirect
from werkzeug.security import check_password_hash, generate_password_hash
import secrets

# Keep users logged in for 30 days (until they log out)
app.permanent_session_lifetime = timedelta(days=30)

# Blocks any route if nobody is logged in
def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            # pages go back to the landing page, data routes get a 401
            if request.path in ('/dashboard', '/choose-department'):
                return redirect('/')
            return jsonify({'error': 'User not logged in'}), 401
        return f(*args, **kwargs)
    return wrapper

@app.route("/offline")
def offline():
    return render_template("offline.html")

@app.route("/")
def home():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return render_template("mailsense-landing-page.html")

@app.route('/login')
def login():
    redirect_uri = url_for('auth', _external=True)
    return oauth.google.authorize_redirect(redirect_uri, access_type='offline', prompt='consent')

@app.route('/auth/callback')
def auth():
    token = oauth.google.authorize_access_token()
    session.permanent = True
    session['user'] = token['userinfo']

    google_sub = token['userinfo']['sub']
    email = token['userinfo']['email']
    name = token['userinfo']['name']
    picture_url = token['userinfo']['picture']
    access_token = token['access_token']
    refresh_token = token.get('refresh_token')  # Use .get() to avoid KeyError if refresh_token is not present
    token_expiry = token['expires_at']

    print(google_sub, email, name, picture_url, access_token, refresh_token, token_expiry)

    # Insert or update user in the database
    user_id = db_handler.insert_user(
        google_sub, email, name, picture_url, access_token, refresh_token, token_expiry
    )
    
    initialize_sync(user_id)
    start_watch(user_id)

    session['user_id'] = user_id

    # New users must pick their department first
    if not db_handler.user_has_department(user_id):
        return redirect(url_for('choose_department'))

    return redirect(url_for('dashboard'))

@app.route('/choose-department', methods=['GET', 'POST'])
@login_required
def choose_department():
    user_id = session['user_id']

    if request.method == 'POST':
        department_id = request.form.get('department_id')
        db_handler.set_user_department(user_id, department_id)
        return redirect(url_for('dashboard'))

    departments = db_handler.get_all_departments()
    return render_template('choose_department.html', departments=departments)

@app.route('/logout')  
def logout():
    session.clear()
    return redirect('/')


@app.route("/dashboard")
@login_required
def dashboard():
    user_id = session.get('user_id')
    if user_id and not db_handler.user_has_department(user_id):
        return redirect(url_for('choose_department'))
    return render_template("index.html", name = session['user']['name'], email = session['user']['email'], picture_url = session['user']['picture'] or url_for('static', filename='default-image.png'))

#TO GET EMAILS FROM THE DATABASE
@app.route("/emails")
@login_required
def get_emails():
    priority = request.args.get('priority', 'all')

    query = "SELECT * FROM emails WHERE user_id = %s"
    params = (session['user_id'],)

    if priority != 'all':
        query += " AND priority = %s"
        params += (priority,)

    query += " ORDER BY created_at DESC"

    conn = db_handler.get_connection()
    if conn:
        cursor = conn.cursor()
        cursor.execute(query, params)
        emails = cursor.fetchall()
        conn.close()

    result = []
    for email in emails:
        result.append({
            'id': email[0],
            'user_id': email[1],
            'subject': decrypt_text(email[2]),
            'sender': decrypt_text(email[3]),
            'snippet': decrypt_text(email[4]),
            'priority': email[5],
            'reason': email[6],
            'created_at': email[7]
        })
    #print(result)

    return jsonify({'priority': priority, 'emails': result})


@app.route('/emails/<int:id>/priority', methods=['PATCH'])
@login_required
def update_priority(id):
    data = request.get_json()
    new_priority = data.get('priority')

    if new_priority not in ('High', 'Medium', 'Low'):
        return jsonify({'error': 'invalid priority'}), 400

    conn = db_handler.get_connection()
    if conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE emails SET priority = %s WHERE id = %s AND user_id = %s",
            (new_priority, id, session['user_id'])
        )
        conn.commit()
        conn.close()

    return jsonify({'success': True})


@app.route('/emails/<int:id>')
@login_required
def get_email_detail(id):
    query = "SELECT * FROM emails WHERE id = %s AND user_id = %s"
    params = (id, session['user_id'])
    
    conn = db_handler.get_connection()
    if conn:
        cursor = conn.cursor()
        cursor.execute(query, params)
        emails = cursor.fetchall()
        conn.close()

    if not emails:
        return jsonify({'error': 'Email content not found'}), 404

    result = []
    for email in emails:
        result.append({
            'id': email[0],
            'user_id': email[1],
            'subject': decrypt_text(email[2]),
            'sender': decrypt_text(email[3]),
            'snippet': decrypt_text(email[4]),
            'priority': email[5],
            'reason': email[6],
            'created_at': email[7]
        })

    return jsonify({
        'emails': result
    })

@app.route('/revoke-access')
@login_required
def revoke_access():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'User not logged in'}), 401

    try:
        db_handler.revoke_user_access(user_id)
        session.clear()
        return redirect('/')
    except Exception as e:
        print(f"Error revoking access for user {user_id}: {e}")
        return jsonify({'error': 'Failed to revoke access'}), 500
    
def clean_priority_rules(text):
    text = (text or "").replace("\n", ",")
    # list numbering such as "1. " or "2) " becomes a separator: "1. SIWES 2. exams" -> ",SIWES,exams"
    text = re.sub(r'(?:^|[\s,])\(?\d{1,2}[.)]\s+', ',', text)
    result, seen, total = [], set(), 0
    for part in text.split(","):
        entry = re.sub(r'^[\s\-*•·–]+', '', part)               # leading bullets or dashes
        entry = re.sub(r'^\d{1,2}[.)](?=[A-Za-z])', '', entry)    # numbering stuck to the word: "1.SIWES"
        entry = " ".join(entry.split())[:60]                      # trim spaces, max 60 characters per entry
        if not entry or entry.lower() in seen:                    # skip empty and repeated entries
            continue
        if total + len(entry) + 2 > 500 or len(result) >= 20:
            break
        seen.add(entry.lower()); result.append(entry); total += len(entry) + 2
    return ", ".join(result)


@app.route('/api/priority-rules', methods=['GET', 'POST'])
@login_required
def priority_rules():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'User not logged in'}), 401

    if request.method == 'POST':
        data = request.get_json() or {}
        rules = clean_priority_rules(data.get('rules'))
        db_handler.set_priority_rules(user_id, rules)
        return jsonify({'success': True, 'rules': rules})

    return jsonify({'rules': db_handler.get_priority_rules(user_id)})


@app.route('/api/complaints', methods=['POST'])
@login_required
def submit_complaint():
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'User not logged in'}), 401

    data = request.get_json() or {}
    message = (data.get('message') or '').strip()
    if not message:
        return jsonify({'error': 'Complaint cannot be empty'}), 400
    message = message[:1000]

    try:
        email_id = int(data.get('email_id')) if data.get('email_id') else None
    except (TypeError, ValueError):
        email_id = None

    db_handler.insert_complaint(user_id, message, email_id)
    return jsonify({'success': True})

@app.route('/api/my-complaints')
@login_required
def my_complaints():
    return jsonify(db_handler.get_user_complaints(session['user_id']))

@app.route('/api/save-subscription', methods=['POST'])
@login_required
def save_subscription():
    subscription = request.get_json()

    endpoint = subscription['endpoint']
    encryption_key = subscription['keys']['p256dh']
    auth_key = subscription['keys']['auth']

    user_id = session['user_id']

    db_handler.save_push_subscription(user_id, endpoint, encryption_key, auth_key)

    return jsonify({'status': 'ok'})

@app.route('/push/unsubscribe', methods=['POST'])
def unsubscribe():
    endpoint = request.get_json()['endpoint']
    db_handler.delete_push_subscription(endpoint)
    return '', 204

@app.route('/sw.js')
def service_worker():
    return app.send_static_file('sw.js')


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            if request.path.startswith("/admin/api/"):
                return jsonify({"error": "Not logged in"}), 401
            return redirect("/admin/login")
        return f(*args, **kwargs)
    return wrapper


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if session.get("is_admin"):
        return redirect("/admin")

    error = None

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        conn = db_handler.get_connection()

        if not conn:
            error = "Unable to connect to the database"
        else:
            try:
                cur = conn.cursor()

                cur.execute("""
                    SELECT username, password_hash, role
                    FROM admins
                    WHERE username = %s
                    LIMIT 1
                """, (username,))

                admin = cur.fetchone()

                if admin and check_password_hash(admin[1], password):
                    session["is_admin"] = True
                    session["admin_username"] = admin[0]
                    session["role"] = admin[2]

                    print("Logged in admin:", admin[0])
                    print("Admin role from database:", admin[2])
                    print("Role stored in session:", session.get("role"))

                    return redirect("/admin")

                error = "Wrong username or password"

            except Exception as e:
                print(f"Admin login error: {e}")
                error = "An error occurred during login"

            finally:
                cur.close()
                conn.close()

    return render_template("admin_login.html", error=error)


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)    # only the admin flag, so a student logged in on the same browser stays logged in
    return redirect("/admin/login")


#ADMIN ROUTES
@app.route("/admin")
@admin_required
def admin_page():
    return render_template("admin.html")


@app.route("/admin/api/stats")
@admin_required
def api_stats():
    return jsonify(get_stats())


@app.route("/admin/api/departments")
@admin_required
def api_departments():
    return jsonify(get_departments_for_admin())


@app.route("/admin/api/users")
@admin_required
def api_users():
    department_id = request.args.get("department_id")   # empty = all departments
    return jsonify(get_users(department_id))


@app.route("/admin/api/complaints")
@admin_required
def api_complaints():
    status = request.args.get("status", "all")           # all / pending / replied
    return jsonify(get_complaints(status))


@app.route("/admin/api/complaints/<int:complaint_id>/reply", methods=["POST"])
@admin_required
def api_reply(complaint_id):
    reply_text = (request.get_json().get("reply") or "").strip()
    if not reply_text:
        return jsonify({"error": "Reply cannot be empty"}), 400
    save_reply(complaint_id, reply_text)
    return jsonify({"ok": True})

import psycopg2.extras
from flask import jsonify

@app.route("/admin/api/admins")
def get_admins():

    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    if session.get("role") != "super_admin":
        return jsonify({"error": "Forbidden"}), 403

    conn = db_handler.get_connection()

    if not conn:
        return jsonify({"error": "Database connection failed"}), 500

    cur = None

    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        cur.execute("""
            SELECT id, username, role, created_at
            FROM admins
            ORDER BY created_at DESC
        """)

        admins = cur.fetchall()

        return jsonify([
            {
                **admin,
                "created_at": admin["created_at"].isoformat()
                    if admin["created_at"] else None
            }
            for admin in admins
        ])

    except Exception as e:
        print(f"Error fetching admins: {e}")
        return jsonify({"error": "Unable to fetch admins"}), 500

    finally:
        if cur:
            cur.close()
        conn.close()

def generate_admin_invitation_code():
    # Generate a random invitation code
    code = "ADM-" + secrets.token_hex(4).upper()

    # Hash the code before storing it
    code_hash = generate_password_hash(code)

    conn = db_handler.get_connection()

    if not conn:
        return None

    try:
        cur = conn.cursor()

        # Deactivate previous invitation codes
        cur.execute("""
            UPDATE admin_invitation_codes
            SET is_active = FALSE
            WHERE is_active = TRUE
        """)

        # Set expiration time to 30 minutes
        expires_at = datetime.now() + timedelta(minutes=30)

        # Store the new invitation code
        cur.execute("""
            INSERT INTO admin_invitation_codes
            (code_hash, expires_at, is_active)
            VALUES (%s, %s, TRUE)
        """, (code_hash, expires_at))

        conn.commit()

        return code

    except Exception as e:
        conn.rollback()
        print(f"Invitation code generation error: {e}")
        return None

    finally:
        conn.close()

@app.route("/admin/api/generate-invitation", methods=["POST"])
def generate_invitation():

    # Check authentication
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    # Check super admin role
    if session.get("role") != "super_admin":
        return jsonify({"error": "Forbidden"}), 403

    # Generate invitation code
    code = generate_admin_invitation_code()

    if not code:
        return jsonify({
            "error": "Unable to generate invitation code"
        }), 500

    return jsonify({
        "success": True,
        "code": code,
        "expires_in": 30
    }), 200

@app.route("/admin/register", methods=["GET", "POST"])
def admin_register():

    error = None
    success = None

    if request.method == "POST":

        invitation_code = request.form.get("invitation_code", "").strip().upper()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        # Check that all fields are provided
        if not invitation_code or not username or not password or not confirm_password:
            error = "All fields are required."

        elif len(username) < 3:
            error = "Username must contain at least 3 characters."

        elif len(password) < 8:
            error = "Password must contain at least 8 characters."

        elif password != confirm_password:
            error = "Passwords do not match."

        else:
            conn = db_handler.get_connection()

            if not conn:
                error = "Unable to connect to the database."

            else:
                cur = None

                try:
                    cur = conn.cursor()

                    # Find the currently active, unexpired invitation code
                    cur.execute("""
                        SELECT id, code_hash
                        FROM admin_invitation_codes
                        WHERE is_active = TRUE
                        AND expires_at > CURRENT_TIMESTAMP
                        ORDER BY created_at DESC
                        LIMIT 1
                    """)

                    invitation = cur.fetchone()

                    # Validate invitation code
                    if not invitation or not check_password_hash(
                        invitation[1], invitation_code
                    ):
                        error = "Invalid or expired invitation code."

                    else:
                        # Check whether username already exists
                        cur.execute("""
                            SELECT id
                            FROM admins
                            WHERE LOWER(username) = LOWER(%s)
                            LIMIT 1
                        """, (username,))

                        existing_admin = cur.fetchone()

                        if existing_admin:
                            error = "This username is already taken."

                        else:
                            # Hash the new admin's password
                            password_hash = generate_password_hash(password)

                            # Create the new admin account
                            cur.execute("""
                                INSERT INTO admins
                                (username, password_hash, role)
                                VALUES (%s, %s, %s)
                            """, (username, password_hash, "admin"))

                            conn.commit()

                            success = "Your admin account has been created successfully. You can now log in."

                except Exception as e:
                    conn.rollback()
                    print(f"Admin registration error: {e}")
                    error = "An error occurred during registration."

                finally:
                    if cur:
                        cur.close()

                    conn.close()

    return render_template(
        "admin_register.html",
        error=error,
        success=success
    )


@app.route("/admin/forgot-password", methods=["GET", "POST"])
def admin_forgot_password():

    error = None
    success = None

    if request.method == "POST":

        invitation_code = request.form.get(
            "invitation_code", ""
        ).strip().upper()

        username = request.form.get(
            "username", ""
        ).strip()

        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not invitation_code or not username or not password or not confirm_password:
            error = "All fields are required."

        elif len(password) < 8:
            error = "Password must contain at least 8 characters."

        elif password != confirm_password:
            error = "Passwords do not match."

        else:
            conn = db_handler.get_connection()

            if not conn:
                error = "Unable to connect to the database."

            else:
                cur = None

                try:
                    cur = conn.cursor()

                    # Retrieve the active, unexpired invitation code
                    cur.execute("""
                        SELECT code_hash
                        FROM admin_invitation_codes
                        WHERE is_active = TRUE
                        AND expires_at > CURRENT_TIMESTAMP
                        ORDER BY created_at DESC
                        LIMIT 1
                    """)

                    invitation = cur.fetchone()

                    # Validate invitation code
                    if not invitation or not check_password_hash(
                        invitation[0], invitation_code
                    ):
                        error = "Invalid or expired invitation code."

                    else:
                        # Find the admin account
                        cur.execute("""
                            SELECT id
                            FROM admins
                            WHERE LOWER(username) = LOWER(%s)
                            LIMIT 1
                        """, (username,))

                        admin = cur.fetchone()

                        if not admin:
                            error = "Invalid username or invitation code."

                        else:
                            # Hash the new password
                            new_password_hash = generate_password_hash(password)

                            # Update the admin password
                            cur.execute("""
                                UPDATE admins
                                SET password_hash = %s
                                WHERE id = %s
                            """, (new_password_hash, admin[0]))

                            conn.commit()

                            success = "Password changed successfully. You can now log in."

                except Exception as e:
                    conn.rollback()
                    print(f"Password reset error: {e}")
                    error = "An error occurred while resetting your password."

                finally:
                    if cur:
                        cur.close()

                    conn.close()

    return render_template(
        "admin_forgot_password.html",
        error=error,
        success=success
    )


if __name__ == "__main__":
    app.run()