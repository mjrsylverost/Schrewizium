import os
import re
import json
import time
import uuid
from datetime import datetime, timezone, timedelta
from functools import wraps

from flask import Flask, render_template, request, jsonify, session
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "schrewizium-victorian-alpine-secret-2026")

DATABASE_URL = os.environ.get("DATABASE_URL")

BASE_UPLOAD = os.path.join("static", "uploads")
AVATAR_UPLOAD = os.path.join(BASE_UPLOAD, "avatars")
FILE_UPLOAD = os.path.join(BASE_UPLOAD, "files")
os.makedirs(AVATAR_UPLOAD, exist_ok=True)
os.makedirs(FILE_UPLOAD, exist_ok=True)

app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024  # 12 MB max upload
ALLOWED_AVATAR_EXT = {"png", "jpg", "jpeg", "gif", "webp"}

# IST (+05:30) for Christmas event & gift unlock
IST = timezone(timedelta(hours=5, minutes=30))

# In-memory real-time caches (eliminates heavy DB writes for presence & typing)
ONLINE_USERS = {}    # {username: {"ts": float, "status": "online"|"idle"|"dnd"}}
TYPING_USERS = {}    # {room_id: {username: expires_ts}}
ROOM_VERSIONS = {}   # {room_id: int_timestamp} tracks edits/deletes/reactions for fast delta sync

# Connection pool for Neon PostgreSQL
pool = None
def get_pool():
    global pool
    if pool is None and DATABASE_URL:
        pool = ThreadedConnectionPool(1, 12, dsn=DATABASE_URL, sslmode="require")
    return pool

def get_db():
    p = get_pool()
    if p:
        return p.getconn()
    return psycopg2.connect(DATABASE_URL, sslmode="require")

def release_db(conn):
    p = get_pool()
    if p and conn:
        p.putconn(conn)
    elif conn:
        conn.close()

def bump_room_version(room_id):
    ROOM_VERSIONS[room_id] = int(time.time() * 1000)

def init_db():
    if not DATABASE_URL:
        return
    conn = get_db()
    try:
        with conn.cursor() as cur:
            # 1. Users table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    username VARCHAR(32) UNIQUE NOT NULL,
                    display_name VARCHAR(48) DEFAULT '',
                    password_hash TEXT NOT NULL,
                    avatar TEXT DEFAULT '',
                    banner_color VARCHAR(16) DEFAULT '#4a1525',
                    bio TEXT DEFAULT 'Chilling in Schrewizium.',
                    status_text VARCHAR(64) DEFAULT 'Cozy winter vibes',
                    presence_mode VARCHAR(16) DEFAULT 'online',
                    role_badge VARCHAR(32) DEFAULT 'Citizen',
                    theme VARCHAR(32) DEFAULT 'burgundy',
                    gift_claimed BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # Safe column migrations for existing Neon DBs
            user_cols = [
                ("display_name", "VARCHAR(48) DEFAULT ''"),
                ("avatar", "TEXT DEFAULT ''"),
                ("banner_color", "VARCHAR(16) DEFAULT '#4a1525'"),
                ("bio", "TEXT DEFAULT 'Chilling in Schrewizium.'"),
                ("status_text", "VARCHAR(64) DEFAULT 'Cozy winter vibes'"),
                ("presence_mode", "VARCHAR(16) DEFAULT 'online'"),
                ("role_badge", "VARCHAR(32) DEFAULT 'Citizen'"),
                ("theme", "VARCHAR(32) DEFAULT 'burgundy'"),
                ("gift_claimed", "BOOLEAN DEFAULT FALSE"),
            ]
            for col, definition in user_cols:
                cur.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col} {definition};")

            # 2. Rooms (Hall + Private GCs)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS rooms (
                    id VARCHAR(64) PRIMARY KEY,
                    name VARCHAR(64) NOT NULL,
                    topic VARCHAR(140) DEFAULT 'Cozy Victorian Alpine Lounge',
                    is_private BOOLEAN DEFAULT FALSE,
                    created_by VARCHAR(32) DEFAULT 'system',
                    members TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cur.execute("ALTER TABLE rooms ADD COLUMN IF NOT EXISTS topic VARCHAR(140) DEFAULT 'Cozy Victorian Alpine Lounge';")

            # 3. Messages
            cur.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id SERIAL PRIMARY KEY,
                    room VARCHAR(64) NOT NULL DEFAULT 'hall',
                    sender VARCHAR(32) NOT NULL,
                    content TEXT DEFAULT '',
                    file_url TEXT DEFAULT '',
                    file_name TEXT DEFAULT '',
                    file_type VARCHAR(24) DEFAULT '',
                    reply_to_id INTEGER DEFAULT NULL,
                    reactions JSONB DEFAULT '{}'::jsonb,
                    is_pinned BOOLEAN DEFAULT FALSE,
                    is_edited BOOLEAN DEFAULT FALSE,
                    is_deleted BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            msg_cols = [
                ("file_url", "TEXT DEFAULT ''"),
                ("file_name", "TEXT DEFAULT ''"),
                ("file_type", "VARCHAR(24) DEFAULT ''"),
                ("reply_to_id", "INTEGER DEFAULT NULL"),
                ("reactions", "JSONB DEFAULT '{}'::jsonb"),
                ("is_pinned", "BOOLEAN DEFAULT FALSE"),
                ("is_edited", "BOOLEAN DEFAULT FALSE"),
                ("is_deleted", "BOOLEAN DEFAULT FALSE"),
            ]
            for col, definition in msg_cols:
                cur.execute(f"ALTER TABLE messages ADD COLUMN IF NOT EXISTS {col} {definition};")

            # 4. Unread tracking per user per room
            cur.execute("""
                CREATE TABLE IF NOT EXISTS read_states (
                    username VARCHAR(32) NOT NULL,
                    room VARCHAR(64) NOT NULL,
                    last_read_id INTEGER DEFAULT 0,
                    PRIMARY KEY (username, room)
                );
            """)

            # Performance indexes
            cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages (room, id DESC);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_pinned ON messages (room, is_pinned) WHERE is_pinned = TRUE;")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users (username);")

            # Default "Hall" GC
            cur.execute("""
                INSERT INTO rooms (id, name, topic, is_private, created_by, members)
                VALUES ('hall', 'The Hall', 'Main Victorian & Alpine Hearth', FALSE, 'system', '')
                ON CONFLICT (id) DO NOTHING;
            """)
        conn.commit()
    finally:
        release_db(conn)

if DATABASE_URL:
    try:
        init_db()
    except Exception as e:
        print("DB init warning:", e)

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "username" not in session:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated

def get_christmas_state():
    now = datetime.now(IST)
    is_event = (now.month == 12 and 20 <= now.day <= 29)
    is_gift_unlocked = (now.month == 12 and now.day >= 25)
    return {
        "is_christmas": is_event,
        "gift_unlocked": is_gift_unlocked,
        "server_date": now.strftime("%Y-%m-%d"),
        "palette": ["victorian_burgundy", "evergreen", "midnight_frost"]
    }

def allowed_avatar(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_AVATAR_EXT

def can_access_room(room_row, username):
    if not room_row:
        return False
    if not room_row["is_private"]:
        return True
    if room_row["created_by"] == username:
        return True
    members = [m.strip() for m in (room_row["members"] or "").split(",") if m.strip()]
    return username in members

# ---------------- AUTH ROUTES ----------------

@app.route("/")
def index():
    logged_in = "username" in session
    return render_template(
        "index.html",
        logged_in=logged_in,
        username=session.get("username", ""),
        christmas=get_christmas_state()
    )

@app.route("/api/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}
    username = re.sub(r"[^a-z0-9_.]", "", (data.get("username") or "").strip().lower())
    display_name = (data.get("display_name") or username).strip()[:48]
    password = data.get("password") or ""

    if len(username) < 2 or len(username) > 24:
        return jsonify({"error": "Username must be 2–24 chars (letters, numbers, _, .)"}), 400
    if len(password) < 4:
        return jsonify({"error": "Password must be at least 4 characters"}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM users;")
            is_first = cur.fetchone()[0] == 0
            badge = "Founder" if is_first else "Citizen"
            cur.execute("""
                INSERT INTO users (username, display_name, password_hash, role_badge)
                VALUES (%s, %s, %s, %s)
            """, (username, display_name, generate_password_hash(password), badge))
        conn.commit()
        session["username"] = username
        ONLINE_USERS[username] = {"ts": time.time(), "status": "online"}
        return jsonify({"ok": True, "username": username})
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        return jsonify({"error": "Username already taken"}), 409
    finally:
        release_db(conn)

@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM users WHERE username = %s", (username,))
            user = cur.fetchone()
        if not user or not check_password_hash(user["password_hash"], password):
            return jsonify({"error": "Invalid username or password"}), 401
        session["username"] = username
        ONLINE_USERS[username] = {"ts": time.time(), "status": user.get("presence_mode") or "online"}
        return jsonify({"ok": True, "username": username})
    finally:
        release_db(conn)

@app.route("/api/logout", methods=["POST"])
def logout():
    user = session.pop("username", None)
    if user:
        ONLINE_USERS.pop(user, None)
    return jsonify({"ok": True})

# ---------------- ULTRA-FAST DELTA SYNC ----------------

@app.route("/api/sync", methods=["GET"])
@login_required
def sync():
    me = session["username"]
    room = request.args.get("room", "hall")
    since_id = int(request.args.get("since_id", 0))
    client_ver = int(request.args.get("room_ver", 0))
    now_ts = time.time()

    # Keep user heartbeat alive without hitting DB
    prev_status = ONLINE_USERS.get(me, {}).get("status", "online")
    ONLINE_USERS[me] = {"ts": now_ts, "status": prev_status}

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Verify room access
            cur.execute("SELECT * FROM rooms WHERE id = %s", (room,))
            room_row = cur.fetchone()
            if not room_row:
                room = "hall"
                cur.execute("SELECT * FROM rooms WHERE id = 'hall'")
                room_row = cur.fetchone()
            elif not can_access_room(room_row, me):
                return jsonify({"error": "Access denied to this GC"}), 403

            server_ver = ROOM_VERSIONS.get(room, 1)
            force_refresh = (since_id == 0) or (client_ver != server_ver)

            if force_refresh:
                cur.execute("""
                    SELECT * FROM (
                        SELECT m.*, r.sender AS reply_sender, r.content AS reply_content, r.is_deleted AS reply_deleted
                        FROM messages m
                        LEFT JOIN messages r ON m.reply_to_id = r.id
                        WHERE m.room = %s
                        ORDER BY m.id DESC
                        LIMIT 50
                    ) sub ORDER BY id ASC
                """, (room,))
                messages = cur.fetchall()
            else:
                cur.execute("""
                    SELECT m.*, r.sender AS reply_sender, r.content AS reply_content, r.is_deleted AS reply_deleted
                    FROM messages m
                    LEFT JOIN messages r ON m.reply_to_id = r.id
                    WHERE m.room = %s AND m.id > %s
                    ORDER BY m.id ASC
                    LIMIT 50
                """, (room, since_id))
                messages = cur.fetchall()

            max_msg_id = since_id
            for msg in messages:
                if msg["id"] > max_msg_id:
                    max_msg_id = msg["id"]
                if msg.get("is_deleted"):
                    msg["content"] = "Message deleted."
                    msg["file_url"] = ""
                if msg.get("created_at"):
                    msg["created_at"] = msg["created_at"].strftime("%I:%M %p")

            # Mark current room as read up to max_msg_id
            if max_msg_id > 0:
                cur.execute("""
                    INSERT INTO read_states (username, room, last_read_id)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (username, room)
                    DO UPDATE SET last_read_id = GREATEST(read_states.last_read_id, EXCLUDED.last_read_id);
                """, (me, room, max_msg_id))
                conn.commit()

            # Fetch accessible rooms + unread counts
            cur.execute("SELECT * FROM rooms ORDER BY is_private ASC, created_at ASC")
            all_rooms = cur.fetchall()

            cur.execute("SELECT room, last_read_id FROM read_states WHERE username = %s", (me,))
            reads = {r["room"]: r["last_read_id"] for r in cur.fetchall()}

            cur.execute("SELECT room, COALESCE(MAX(id), 0) AS latest_id FROM messages GROUP BY room")
            latest_map = {r["room"]: r["latest_id"] for r in cur.fetchall()}

            visible_rooms = []
            for rm in all_rooms:
                if can_access_room(rm, me):
                    rid = rm["id"]
                    rm["has_unread"] = (rid != room) and (latest_map.get(rid, 0) > reads.get(rid, 0))
                    visible_rooms.append(rm)

            # Fetch all member profiles for Discord member sidebar & popouts
            cur.execute("""
                SELECT username, display_name, avatar, banner_color, bio,
                       status_text, presence_mode, role_badge, theme, gift_claimed
                FROM users
                ORDER BY username ASC
            """)
            users = cur.fetchall()
            for u in users:
                live = ONLINE_USERS.get(u["username"])
                is_online = bool(live and (now_ts - live["ts"]) < 25)
                u["online"] = is_online
                u["effective_status"] = (live["status"] if is_online else "offline")

        # Active typers in current room
        room_typers = TYPING_USERS.get(room, {})
        active_typing = [u for u, exp in room_typers.items() if exp > now_ts and u != me]

        return jsonify({
            "messages": messages,
            "full_replace": force_refresh,
            "room_ver": server_ver,
            "rooms": visible_rooms,
            "users": users,
            "typing": active_typing,
            "christmas": get_christmas_state()
        })
    finally:
        release_db(conn)

# ---------------- MESSAGING, REPLIES, REACTIONS, EDITS & PINS ----------------

@app.route("/api/send", methods=["POST"])
@login_required
def send_message():
    me = session["username"]
    room = request.form.get("room", "hall")
    content = (request.form.get("content") or "").strip()
    reply_to_id = request.form.get("reply_to_id")
    reply_to_id = int(reply_to_id) if reply_to_id and reply_to_id.isdigit() else None

    file_url = ""
    file_name = ""
    file_type = ""
    if "file" in request.files:
        f = request.files["file"]
        if f and f.filename:
            safe = secure_filename(f.filename)
            ext = safe.rsplit(".", 1)[1].lower() if "." in safe else ""
            unique_name = f"{int(time.time())}_{uuid.uuid4().hex[:6]}_{safe}"
            f.save(os.path.join(FILE_UPLOAD, unique_name))
            file_url = f"/static/uploads/files/{unique_name}"
            file_name = safe
            file_type = "image" if ext in {"png", "jpg", "jpeg", "gif", "webp"} else "file"

    if not content and not file_url:
        return jsonify({"error": "Cannot send empty message"}), 400

    if room in TYPING_USERS:
        TYPING_USERS[room].pop(me, None)

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM rooms WHERE id = %s", (room,))
            rm = cur.fetchone()
            if not rm:
                return jsonify({"error": "Room not found"}), 404

            cur.execute("""
                INSERT INTO messages (room, sender, content, file_url, file_name, file_type, reply_to_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (room, me, content, file_url, file_name, file_type, reply_to_id))
        conn.commit()
        return jsonify({"ok": True})
    finally:
        release_db(conn)

@app.route("/api/message/edit", methods=["POST"])
@login_required
def edit_message():
    me = session["username"]
    data = request.get_json(silent=True) or {}
    msg_id = data.get("msg_id")
    new_content = (data.get("content") or "").strip()
    if not msg_id or not new_content:
        return jsonify({"error": "Missing message ID or content"}), 400

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT room, sender FROM messages WHERE id = %s AND is_deleted = FALSE", (msg_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Message not found"}), 404
            if row["sender"] != me:
                return jsonify({"error": "You can only edit your own messages"}), 403

            cur.execute("UPDATE messages SET content = %s, is_edited = TRUE WHERE id = %s", (new_content, msg_id))
        conn.commit()
        bump_room_version(row["room"])
        return jsonify({"ok": True})
    finally:
        release_db(conn)

@app.route("/api/message/delete", methods=["POST"])
@login_required
def delete_message():
    me = session["username"]
    data = request.get_json(silent=True) or {}
    msg_id = data.get("msg_id")

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT room, sender FROM messages WHERE id = %s", (msg_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Message not found"}), 404
            if row["sender"] != me:
                return jsonify({"error": "You can only delete your own messages"}), 403

            cur.execute("UPDATE messages SET is_deleted = TRUE, content = '', file_url = '' WHERE id = %s", (msg_id,))
        conn.commit()
        bump_room_version(row["room"])
        return jsonify({"ok": True})
    finally:
        release_db(conn)

@app.route("/api/message/pin", methods=["POST"])
@login_required
def toggle_pin():
    data = request.get_json(silent=True) or {}
    msg_id = data.get("msg_id")

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT room, is_pinned FROM messages WHERE id = %s AND is_deleted = FALSE", (msg_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Message not found"}), 404
            new_state = not bool(row["is_pinned"])
            cur.execute("UPDATE messages SET is_pinned = %s WHERE id = %s", (new_state, msg_id))
        conn.commit()
        bump_room_version(row["room"])
        return jsonify({"ok": True, "is_pinned": new_state})
    finally:
        release_db(conn)

@app.route("/api/pins", methods=["GET"])
@login_required
def get_pins():
    room = request.args.get("room", "hall")
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT id, sender, content, file_url, file_name, created_at
                FROM messages
                WHERE room = %s AND is_pinned = TRUE AND is_deleted = FALSE
                ORDER BY id DESC LIMIT 25
            """, (room,))
            pins = cur.fetchall()
            for p in pins:
                if p.get("created_at"):
                    p["created_at"] = p["created_at"].strftime("%b %d, %I:%M %p")
        return jsonify({"pins": pins})
    finally:
        release_db(conn)

@app.route("/api/react", methods=["POST"])
@login_required
def react_message():
    me = session["username"]
    data = request.get_json(silent=True) or {}
    msg_id = data.get("msg_id")
    emoji = (data.get("emoji") or "").strip()[:16]
    if not msg_id or not emoji:
        return jsonify({"error": "Missing fields"}), 400

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT room, reactions FROM messages WHERE id = %s AND is_deleted = FALSE", (msg_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Message not found"}), 404
            reactions = row["reactions"] or {}
            users_list = reactions.get(emoji, [])
            if me in users_list:
                users_list.remove(me)
            else:
                users_list.append(me)
            if users_list:
                reactions[emoji] = users_list
            else:
                reactions.pop(emoji, None)

            cur.execute("UPDATE messages SET reactions = %s::jsonb WHERE id = %s", (json.dumps(reactions), msg_id))
        conn.commit()
        bump_room_version(row["room"])
        return jsonify({"ok": True, "reactions": reactions})
    finally:
        release_db(conn)

@app.route("/api/search", methods=["GET"])
@login_required
def search_messages():
    me = session["username"]
    room = request.args.get("room", "hall")
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": []})

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM rooms WHERE id = %s", (room,))
            rm = cur.fetchone()
            if not can_access_room(rm, me):
                return jsonify({"error": "Access denied"}), 403

            cur.execute("""
                SELECT id, sender, content, created_at
                FROM messages
                WHERE room = %s AND is_deleted = FALSE AND content ILIKE %s
                ORDER BY id DESC LIMIT 20
            """, (room, f"%{q}%"))
            results = cur.fetchall()
            for r in results:
                if r.get("created_at"):
                    r["created_at"] = r["created_at"].strftime("%b %d, %I:%M %p")
        return jsonify({"results": results})
    finally:
        release_db(conn)

@app.route("/api/typing", methods=["POST"])
@login_required
def set_typing():
    me = session["username"]
    data = request.get_json(silent=True) or {}
    room = data.get("room", "hall")
    TYPING_USERS.setdefault(room, {})[me] = time.time() + 4.5
    return jsonify({"ok": True})

# ---------------- PRIVATE GC MANAGEMENT ----------------

@app.route("/api/rooms/create", methods=["POST"])
@login_required
def create_room():
    me = session["username"]
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:48]
    topic = (data.get("topic") or "Private Alpine Gathering").strip()[:120]
    members_raw = (data.get("members") or "").strip().lower()
    if not name:
        return jsonify({"error": "GC name is required"}), 400

    room_id = f"gc_{int(time.time())}_{uuid.uuid4().hex[:4]}"
    member_set = {m.strip() for m in members_raw.split(",") if m.strip()}
    member_set.add(me)
    members_str = ",".join(sorted(member_set))

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO rooms (id, name, topic, is_private, created_by, members)
                VALUES (%s, %s, %s, TRUE, %s, %s)
            """, (room_id, name, topic, me, members_str))
        conn.commit()
        return jsonify({"ok": True, "room_id": room_id})
    finally:
        release_db(conn)

@app.route("/api/rooms/manage", methods=["POST"])
@login_required
def manage_room():
    me = session["username"]
    data = request.get_json(silent=True) or {}
    room_id = data.get("room_id")
    action = data.get("action")  # rename, topic, add_member, remove_member, leave, delete

    if room_id == "hall":
        return jsonify({"error": "The Hall cannot be modified or deleted"}), 400

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM rooms WHERE id = %s", (room_id,))
            rm = cur.fetchone()
            if not rm:
                return jsonify({"error": "GC not found"}), 404

            members = [m.strip() for m in (rm["members"] or "").split(",") if m.strip()]
            is_owner = (rm["created_by"] == me)

            if action == "leave":
                if me in members:
                    members.remove(me)
                cur.execute("UPDATE rooms SET members = %s WHERE id = %s", (",".join(members), room_id))
                conn.commit()
                return jsonify({"ok": True})

            if not is_owner:
                return jsonify({"error": "Only the GC creator can manage this room"}), 403

            if action == "delete":
                cur.execute("DELETE FROM messages WHERE room = %s", (room_id,))
                cur.execute("DELETE FROM rooms WHERE id = %s", (room_id,))
            elif action == "rename":
                new_name = (data.get("name") or "").strip()[:48]
                if new_name:
                    cur.execute("UPDATE rooms SET name = %s WHERE id = %s", (new_name, room_id))
            elif action == "topic":
                new_topic = (data.get("topic") or "").strip()[:120]
                cur.execute("UPDATE rooms SET topic = %s WHERE id = %s", (new_topic, room_id))
            elif action == "add_member":
                target = (data.get("username") or "").strip().lower()
                if target and target not in members:
                    members.append(target)
                    cur.execute("UPDATE rooms SET members = %s WHERE id = %s", (",".join(sorted(members)), room_id))
            elif action == "remove_member":
                target = (data.get("username") or "").strip().lower()
                if target in members and target != me:
                    members.remove(target)
                    cur.execute("UPDATE rooms SET members = %s WHERE id = %s", (",".join(sorted(members)), room_id))

        conn.commit()
        return jsonify({"ok": True})
    finally:
        release_db(conn)

# ---------------- PFP / AVATAR & DISCORD PROFILE ----------------

@app.route("/api/profile/avatar", methods=["POST"])
@login_required
def upload_avatar():
    me = session["username"]
    if "avatar" not in request.files:
        return jsonify({"error": "No image file provided"}), 400
    f = request.files["avatar"]
    if not f or not f.filename or not allowed_avatar(f.filename):
        return jsonify({"error": "Allowed formats: png, jpg, jpeg, gif, webp"}), 400

    ext = f.filename.rsplit(".", 1)[1].lower()
    filename = f"pfp_{me}_{int(time.time())}.{ext}"
    save_path = os.path.join(AVATAR_UPLOAD, filename)
    f.save(save_path)
    avatar_url = f"/static/uploads/avatars/{filename}"

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET avatar = %s WHERE username = %s", (avatar_url, me))
        conn.commit()
        return jsonify({"ok": True, "avatar": avatar_url})
    finally:
        release_db(conn)

@app.route("/api/profile", methods=["POST"])
@login_required
def update_profile():
    me = session["username"]
    data = request.get_json(silent=True) or {}
    display_name = (data.get("display_name") or me).strip()[:48]
    bio = (data.get("bio") or "")[:180]
    status_text = (data.get("status_text") or "")[:64]
    banner_color = (data.get("banner_color") or "#4a1525")[:16]
    presence_mode = data.get("presence_mode") if data.get("presence_mode") in {"online", "idle", "dnd"} else "online"
    theme = data.get("theme") if data.get("theme") in {"burgundy", "evergreen", "midnight_frost"} else "burgundy"
    avatar_url = (data.get("avatar") or "").strip()

    ONLINE_USERS[me] = {"ts": time.time(), "status": presence_mode}

    conn = get_db()
    try:
        with conn.cursor() as cur:
            if avatar_url:
                cur.execute("""
                    UPDATE users
                    SET display_name = %s, bio = %s, status_text = %s,
                        banner_color = %s, presence_mode = %s, theme = %s, avatar = %s
                    WHERE username = %s
                """, (display_name, bio, status_text, banner_color, presence_mode, theme, avatar_url, me))
            else:
                cur.execute("""
                    UPDATE users
                    SET display_name = %s, bio = %s, status_text = %s,
                        banner_color = %s, presence_mode = %s, theme = %s
                    WHERE username = %s
                """, (display_name, bio, status_text, banner_color, presence_mode, theme, me))
        conn.commit()
        return jsonify({"ok": True})
    finally:
        release_db(conn)

# ---------------- CHRISTMAS GIFT (DEC 25 UNLOCK) ----------------

@app.route("/api/gift/claim", methods=["POST"])
@login_required
def claim_gift():
    state = get_christmas_state()
    if not state["gift_unlocked"]:
        return jsonify({"error": "Gift stays sealed until December 25th!"}), 403

    me = session["username"]
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE users
                SET gift_claimed = TRUE, role_badge = 'Winter Sovereign'
                WHERE username = %s
            """, (me,))
        conn.commit()
        return jsonify({
            "ok": True,
            "badge": "Winter Sovereign",
            "message": "You unboxed the Alpine Winter Crown & Sovereign Badge!"
        })
    finally:
        release_db(conn)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)