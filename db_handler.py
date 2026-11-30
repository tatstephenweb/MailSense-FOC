import os
from datetime import datetime
import psycopg2
from dotenv import load_dotenv
from crypto import encrypt_text
import requests, scheduler

load_dotenv()


# Database connection with PostgreSQL
# The db_name argument is kept so every existing call like
# get_connection() still works. It is ignored now,
# the real address comes from DATABASE_URL in your .env file.
def get_connection():
    try:
        return psycopg2.connect(os.environ["DATABASE_URL"])
    except Exception as e:
        print(f"Error: {e}")
        return None

# create push notifications table for storing notifications to send to users
def create_admins_table():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS admins (
            id SERIAL PRIMARY KEY,
            username TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()


from werkzeug.security import generate_password_hash

def insert_admin(username, password, role):
    conn = get_connection()

    if not conn:
        return False

    try:
        cur = conn.cursor()

        password_hash = generate_password_hash(password)

        cur.execute(
            """
            INSERT INTO admins (username, password_hash, role)
            VALUES (%s, %s, %s)
            """,
            (username, password_hash, role)
        )

        conn.commit()
        return True

    except Exception as e:
        conn.rollback()
        print(f"Error inserting admin: {e}")
        return False

    finally:
        cur.close()
        conn.close()


def create_users_table():
    conn = get_connection()
    if conn:
        cursor = conn.cursor()
        try:
            # token_expiry is BIGINT because the code stores a Unix timestamp (int)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    google_sub TEXT NOT NULL UNIQUE,
                    picture_url TEXT,
                    access_token TEXT,
                    refresh_token TEXT,
                    token_expiry BIGINT,
                    last_history_id TEXT,
                    priority_rules TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            conn.commit()
            print("Table 'users' created successfully.")
        except Exception as e:
            conn.rollback()
            print(f"Error: {e}")
        conn.close()

def insert_user(google_sub, email, name, picture_url, access_token, refresh_token, token_expiry):
    user_id = None
    conn = get_connection()
    if conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT * FROM users WHERE google_sub = %s", (google_sub,))
            account_exists = cursor.fetchone()
            if account_exists: #CHECK IF THE USER ALREADY EXISTS IN THE DATABASE
                print(f"User with Google sub {google_sub} already exists.")
                #Updating the existing user's tokens and expiry
                if refresh_token:
                    cursor.execute("UPDATE users SET access_token = %s, refresh_token = %s, token_expiry = %s WHERE google_sub = %s",
                                (access_token, refresh_token, token_expiry, google_sub))
                else:
                    cursor.execute("UPDATE users SET access_token = %s, token_expiry = %s WHERE google_sub = %s",
                                (access_token, token_expiry, google_sub))

                conn.commit()
                user_id = account_exists[0]

            else:
                #Inserting a new user into the database if he does not exist
                cursor.execute('''
                    INSERT INTO users (google_sub, email, name, picture_url, access_token, refresh_token, token_expiry)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                ''', (google_sub, email, name, picture_url, access_token, refresh_token, token_expiry))
                user_id = cursor.fetchone()[0]
                conn.commit()
                print (user_id)
                print(f"User {email} inserted successfully.")

        except Exception as e:
            conn.rollback()
            print(f"Error: {e}")
        conn.close()

    return user_id


def get_user_id_by_google_sub(google_sub):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM users WHERE google_sub = %s", (google_sub,))
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def get_priority_rules(user_id):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT priority_rules FROM users WHERE id = %s", (user_id,))
        row = cursor.fetchone()
        return (row[0] or "") if row else ""
    finally:
        conn.close()


def set_priority_rules(user_id, rules):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET priority_rules = %s WHERE id = %s", (rules, user_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_complaints_table():
    conn = get_connection()
    if conn:
        cursor = conn.cursor()
        try:
            # email_id is a plain number (no foreign key) so a complaint can outlive
            # or point at an email without blocking deletes on the emails table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS complaints (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    email_id INTEGER,
                    message TEXT NOT NULL,
                    status TEXT DEFAULT 'open',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                )
            ''')
            conn.commit()
            print("Table 'complaints' created successfully.")
        except Exception as e:
            conn.rollback()
            print(f"Error: {e}")
        conn.close()


def insert_complaint(user_id, message, email_id=None):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        # only keep email_id if that email really belongs to this user
        if email_id is not None:
            cursor.execute("SELECT 1 FROM emails WHERE id = %s AND user_id = %s", (email_id, user_id))
            if not cursor.fetchone():
                email_id = None
        cursor.execute(
            "INSERT INTO complaints (user_id, email_id, message) VALUES (%s, %s, %s)",
            (user_id, email_id, message)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_emails_table():
    conn = get_connection()
    if conn:
        cursor = conn.cursor()
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS emails (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    subject TEXT,
                    sender TEXT,
                    snippet TEXT,
                    priority TEXT,
                    reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                )
            ''')
            conn.commit()
            print("Table 'emails' created successfully.")
        except Exception as e:
            conn.rollback()
            print(f"Error: {e}")
        conn.close()

def insert_email(user_id, subject, sender, snippet, priority, reason):
    
    result = encrypt_text(sender, subject, snippet)
    
    conn = get_connection()
    if conn:
        cursor = conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO emails (user_id, subject, sender, snippet, priority, reason)
                VALUES (%s, %s, %s, %s, %s, %s)
            ''', (user_id, result[1], result[0], result[2], priority, reason))
            conn.commit()
            print(f"Email inserted successfully.")
        except Exception as e:
            conn.rollback()
            print(f"Error: {e}")
        conn.close()

# create push notifications table for storing notifications to send to users
def create_push_subscriptions_table():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL,
            endpoint TEXT NOT NULL UNIQUE,
            encryption_key TEXT NOT NULL,
            auth_key TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
    """)
    conn.commit()
    conn.close()

def save_push_subscription(user_id, endpoint, encryption_key, auth_key):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO push_subscriptions (user_id, endpoint, encryption_key, auth_key)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT(endpoint) DO UPDATE SET
            encryption_key = excluded.encryption_key,
            auth_key = excluded.auth_key
    """, (user_id, endpoint, encryption_key, auth_key))
    print('inserted success')
    conn.commit()
    conn.close()


def get_push_subscriptions(user_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT endpoint, encryption_key, auth_key FROM push_subscriptions WHERE user_id = %s",
        (user_id,)
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def delete_push_subscription(endpoint):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM push_subscriptions WHERE endpoint = %s", (endpoint,))
    conn.commit()
    conn.close()


#get all active high priority emails from the database
def get_active_high_emails():
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, user_id, sender, subject FROM emails WHERE priority = 'High' "
        )
        return cur.fetchall()
    finally:
        conn.close()

def revoke_user_access(user_id):
    # Ask Google to revoke the token. If this fails, the user's data must still be deleted.
    revoked = False
    try:
        tokens = scheduler.get_user_tokens(user_id)
        token = tokens[1] if tokens else None   # revoking the refresh token kills the access token too
        if token:
            resp = requests.post(
                "https://oauth2.googleapis.com/revoke",
                params={"token": token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=10,
            )
            revoked = (resp.status_code == 200)
    except Exception as e:
        print(f"Google token revoke failed for user {user_id}: {e}")

    # ORDER MATTERS in Postgres: child tables first, users last,
    # because emails, push_subscriptions and complaints point to users(id).
    TABLES = {
        'emails': 'user_id',
        'push_subscriptions': 'user_id',
        'complaints': 'user_id',
        'users': 'id',
    }

    conn = get_connection()
    try:
        cursor = conn.cursor()
        for table, column in TABLES.items():
            cursor.execute(f"DELETE FROM {table} WHERE {column} = %s", (user_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return revoked

DEPARTMENTS = [
    ("Software Engineering", ".se@buk.edu.ng"),
    ("Computer Science", ".com@buk.edu.ng"),
    ("Information Technology", ".it@buk.edu.ng"),
]

def create_departments_table():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS departments (
            id SERIAL PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            sender_suffix TEXT NOT NULL
        )
    """)
    # each student belongs to one department
    cur.execute("""
        ALTER TABLE users
        ADD COLUMN IF NOT EXISTS department_id INTEGER REFERENCES departments(id)
    """)
    # the three departments of the faculty (skipped if they already exist)
    for name, suffix in DEPARTMENTS:
        cur.execute(
            "INSERT INTO departments (name, sender_suffix) VALUES (%s, %s) "
            "ON CONFLICT (name) DO NOTHING",
            (name, suffix),
        )
    conn.commit()
    conn.close()


def insert_department(name, sender_suffix):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO departments (name, sender_suffix) VALUES (%s, %s) "
        "ON CONFLICT (name) DO NOTHING",
        (name, sender_suffix.lower()),
    )
    conn.commit()
    conn.close()


def get_all_departments():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, name, sender_suffix FROM departments ORDER BY name")
    rows = cur.fetchall()
    conn.close()
    return rows  # list of (id, name)

def get_all_department_suffixes():
    # every department suffix, e.g. [".se@buk.edu.ng", ".com@buk.edu.ng", ".it@buk.edu.ng"]
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT sender_suffix FROM departments")
    rows = cur.fetchall()
    conn.close()
    return [r[0] for r in rows]


def set_user_department(user_id, department_id):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET department_id = %s WHERE id = %s",
        (department_id, user_id),
    )
    conn.commit()
    conn.close()


def get_department_sender(user_id):
    # returns the department's address suffix for this user (e.g. ".se@buk.edu.ng"), or None
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT d.sender_suffix FROM users u "
        "JOIN departments d ON u.department_id = d.id "
        "WHERE u.id = %s",
        (user_id,),
    )
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None

def user_has_department(user_id):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT department_id FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    conn.close()
    return row is not None and row[0] is not None


#ADMIN DATABASE FUNCTIONS
from datetime import datetime
from psycopg2.extras import RealDictCursor


def _query(sql, params=()):
    # Runs a SELECT and returns a list of dictionaries
    conn = get_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(sql, params)
    rows = [dict(r) for r in cur.fetchall()]
    cur.close()
    conn.close()
    # Turn datetime values into plain text so jsonify and the page can read them
    for row in rows:
        for key, value in row.items():
            if isinstance(value, datetime):
                row[key] = value.isoformat(timespec="seconds")
    return rows


# (named differently on purpose: get_all_departments() above is used by choose_department)
def get_departments_for_admin():
    return _query("SELECT id, name FROM departments ORDER BY name")


_reply_columns_ready = False


def ensure_reply_columns():
    # The complaints table was created without reply columns, so add them once.
    global _reply_columns_ready
    if _reply_columns_ready:
        return
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("ALTER TABLE complaints ADD COLUMN IF NOT EXISTS reply TEXT")
    cur.execute("ALTER TABLE complaints ADD COLUMN IF NOT EXISTS replied_at TIMESTAMP")
    conn.commit()
    cur.close()
    conn.close()
    _reply_columns_ready = True



def get_users(department_id=None):
    # Only counts emails, never reads email content (privacy)
    sql = """SELECT u.id, u.name, u.email, u.picture_url, u.created_at,
                    d.name AS department,
                    (SELECT COUNT(*) FROM emails e WHERE e.user_id = u.id) AS email_count
             FROM users u LEFT JOIN departments d ON u.department_id = d.id"""
    params = []
    if department_id:
        sql += " WHERE u.department_id = %s"
        params.append(int(department_id))
    sql += " ORDER BY u.created_at DESC"
    return _query(sql, params)


def get_complaints(status="all"):
    ensure_reply_columns()
    sql = """SELECT c.id, c.message, c.reply, c.replied_at, c.created_at,
                    u.name, u.email, d.name AS department
             FROM complaints c
             JOIN users u ON c.user_id = u.id
             LEFT JOIN departments d ON u.department_id = d.id"""
    if status == "pending":
        sql += " WHERE c.reply IS NULL"
    elif status == "replied":
        sql += " WHERE c.reply IS NOT NULL"
    sql += " ORDER BY c.created_at DESC"
    return _query(sql)


def save_reply(complaint_id, reply_text):
    ensure_reply_columns()
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("UPDATE complaints SET reply = %s, replied_at = %s, status = 'replied' WHERE id = %s",
                (reply_text, datetime.now().isoformat(timespec="seconds"), complaint_id))
    conn.commit()
    cur.close()
    conn.close()


def get_stats():
    ensure_reply_columns()
    return _query("""SELECT
        (SELECT COUNT(*) FROM users) AS users,
        (SELECT COUNT(*) FROM emails) AS emails,
        (SELECT COUNT(*) FROM complaints) AS complaints,
        (SELECT COUNT(*) FROM complaints WHERE reply IS NULL) AS pending""")[0]

def get_user_complaints(user_id):
    ensure_reply_columns()
    return _query("""SELECT id, message, reply, replied_at, created_at
                     FROM complaints WHERE user_id = %s
                     ORDER BY created_at DESC""", (user_id,))


def create_admin_invitation_codes_table():
    conn = get_connection()

    if not conn:
        return

    try:
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS admin_invitation_codes (
                id SERIAL PRIMARY KEY,
                code_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                is_active BOOLEAN DEFAULT TRUE
            )
        """)

        conn.commit()
        cur.close()

        print("Admin invitation codes table created successfully")

    except Exception as e:
        conn.rollback()
        print(f"Error creating invitation codes table: {e}")

    finally:
        conn.close()

if __name__ == "__main__":
    insert_admin("foc", "Computing", "admin")
    insert_admin("it", "informationTechnology", "admin")
    create_admin_invitation_codes_table()