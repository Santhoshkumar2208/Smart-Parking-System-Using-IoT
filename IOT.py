
from flask import Flask, request, jsonify, render_template_string
from flask_cors import CORS          # ← NEW: pip install flask-cors
import mysql.connector
import razorpay
import re
import time
import threading
import cv2
import numpy as np
import easyocr
from datetime import datetime, date

app = Flask(__name__)
CORS(app)                            # ← NEW: allow React dashboard cross-origin calls

# ══ CONFIG ════════════════════════════════════════════════════
DB_CONFIG = {
    'host':     'localhost',
    'user':     'root',
    'password': '222005',
    'database': 'smart_parking10'
}

RAZORPAY_KEY_ID     = 'rzp_test_SMLdavgktdmESc'
RAZORPAY_KEY_SECRET = 'Sz5esl8qfaMWH6w6NHLnbjQG'
RATE_PER_HOUR       = 40
MINIMUM_FARE        = 10
ALL_SLOTS           = [1, 2, 3, 4]

SERVER_IP   = '10.143.49.148'
HTTP_PORT   = 5000
HTTPS_PORT  = 5001

razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

# ══ IR STATE ══════════════════════════════════════════════════
ir_entry_triggered = False
ir_exit_triggered  = False
ir_busy            = False
ir_entry_last      = 0.0
ir_exit_last       = 0.0
IR_COOLDOWN        = 20

# **NEW: Store temporary entry data before camera scan**
pending_entry = {
    "slot_number": None,
    "entry_time": None,
    "ts": 0.0
}

pending_exit = {
    "vehicle_id": None,
    "fare":       None,
    "order_id":   None,
    "slot":       None,
    "exit_time": None,  # **NEW: Store exit time when IR triggers**
    "ts":         0.0
}
PENDING_EXIT_TTL = 120

# ══ OCR INIT ══════════════════════════════════════════════════
print("[OCR] Loading EasyOCR...")
reader = easyocr.Reader(['en'], gpu=False)
print("[OCR] Ready!")


def get_db():
    return mysql.connector.connect(**DB_CONFIG)


# ══ OCR HELPER ══════════════════════════════════════════════════
def extract_plate(image_bytes):
    try:
        arr  = np.frombuffer(image_bytes, np.uint8)
        img  = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return None
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape
        gray = cv2.resize(gray, (640, int(h * 640 / w)))
        k    = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
        sharp = cv2.filter2D(gray, -1, k)
        _, ot  = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        _, oti = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        ada    = cv2.adaptiveThreshold(sharp, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                       cv2.THRESH_BINARY, 11, 2)
        best_plate, best_conf = None, 0.0
        for name, timg in [('otsu', ot), ('otsu_inv', oti), ('adaptive', ada)]:
            for (_, text, conf) in reader.readtext(timg):
                cleaned = re.sub(r'[^A-Z0-9]', '', text.upper())
                print(f"[OCR] {name}: '{cleaned}' conf={conf:.2f}")
                if conf > 0.3 and len(cleaned) >= 4 and conf > best_conf:
                    best_conf  = conf
                    best_plate = cleaned
                    if conf >= 0.75:
                        print(f"[OCR] Early exit: {cleaned}")
                        return best_plate
        if best_plate:
            print(f"[OCR] Best plate: {best_plate} conf={best_conf:.2f}")
        return best_plate
    except Exception as e:
        print(f"[OCR ERROR] {e}")
        return None


# ══ FUZZY PLATE MATCH ═════════════════════════════════════════
def edit_distance(a, b):
    m, n = len(a), len(b)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev = dp[0]; dp[0] = i
        for j in range(1, n + 1):
            temp = dp[j]
            dp[j] = prev if a[i-1] == b[j-1] else 1 + min(prev, dp[j], dp[j-1])
            prev = temp
    return dp[n]


def match_plate_in_db(plate):
    db  = get_db()
    cur = db.cursor(dictionary=True)
    cur.execute("""
        SELECT vehicle_id, slot_number, entry_time
        FROM vehicles
        WHERE payment_status = 'pending'
        ORDER BY entry_time DESC
    """)
    rows = cur.fetchall()
    cur.close(); db.close()
    best_row, best_dist = None, 999
    for row in rows:
        vid = row['vehicle_id']
        if vid == plate:
            return row, 0, 'exact'
        if abs(len(vid) - len(plate)) <= 2:
            d = edit_distance(plate, vid)
            if d < best_dist:
                best_dist = d; best_row = row
    if best_row and best_dist <= 2:
        return best_row, best_dist, 'fuzzy'
    return None, best_dist, None


# ══════════════════════════════════════════════════════════════
#  DASHBOARD STATS  ← NEW ENDPOINT
#  Called by Dashboard.js every 5 s from /dashboard_stats
# ══════════════════════════════════════════════════════════════

@app.route('/dashboard_stats', methods=['GET'])
def dashboard_stats():
    """
    Returns aggregated stats for the React dashboard top cards:
      - total_slots, occupied_count, available_count, occupancy_pct
      - total_revenue  (all time, paid sessions)
      - today_revenue  (today only, paid sessions)
      - active_sessions (vehicles currently inside, payment pending)
    """
    try:
        db  = get_db()
        cur = db.cursor(dictionary=True)

        # Current slot occupancy
        cur.execute("SELECT DISTINCT slot_number FROM slots WHERE status='OCCUPIED'")
        occupied_count = len(cur.fetchall())
        available_count = len(ALL_SLOTS) - occupied_count

        # Total revenue (all paid sessions ever)
        cur.execute("""
            SELECT COALESCE(SUM(fare_amount), 0) AS total
            FROM vehicles
            WHERE payment_status = 'paid'
        """)
        total_revenue = float(cur.fetchone()['total'])

        # Today's revenue
        today_str = date.today().isoformat()
        cur.execute("""
            SELECT COALESCE(SUM(fare_amount), 0) AS total
            FROM vehicles
            WHERE payment_status = 'paid'
              AND DATE(exit_time) = %s
        """, (today_str,))
        today_revenue = float(cur.fetchone()['total'])

        # Active sessions = vehicles currently inside (payment pending, no exit_time)
        cur.execute("""
            SELECT COUNT(*) AS cnt
            FROM vehicles
            WHERE payment_status = 'pending'
              AND exit_time IS NULL
        """)
        active_sessions = cur.fetchone()['cnt']

        cur.close(); db.close()

        occupancy_pct = round(occupied_count / len(ALL_SLOTS) * 100)

        return jsonify({
            "total_slots":     len(ALL_SLOTS),
            "occupied_count":  occupied_count,
            "available_count": available_count,
            "occupancy_pct":   occupancy_pct,
            "total_revenue":   round(total_revenue, 2),
            "today_revenue":   round(today_revenue, 2),
            "active_sessions": active_sessions
        })
    except Exception as e:
        print(f"[ERROR] dashboard_stats: {e}")
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  VEHICLES LIST  ← NEW ENDPOINT
#  Called by Dashboard.js every 5 s from /vehicles
#  Returns last 50 vehicle records with a unique `id` field
#  so React can use v.id as a stable key (avoids duplicate-key
#  warning when the same plate re-enters the parking lot)
# ══════════════════════════════════════════════════════════════

@app.route('/vehicles', methods=['GET'])
def vehicles_list():
    """
    Returns last 50 vehicle records (most recent first).
    Each record includes an `id` field from the DB auto-increment
    so Dashboard.js can use it as a stable React list key.
    Datetime fields are serialised to ISO strings.
    """
    try:
        db  = get_db()
        cur = db.cursor(dictionary=True)

        # We use created_at as the ordering key so newest entries appear first.
        # The ROWID-style id comes from MySQL's AUTO_INCREMENT on created_at
        # — we generate a stable numeric id using ROW_NUMBER() so the React
        # key is always unique even if the plate repeats.
        cur.execute("""
            SELECT
                (@row_num := @row_num + 1)  AS id,
                vehicle_id,
                slot_number,
                entry_time,
                exit_time,
                duration_mins,
                fare_amount,
                payment_status,
                razorpay_order_id,
                razorpay_payment_id,
                created_at
            FROM vehicles, (SELECT @row_num := 0) AS r
            ORDER BY created_at DESC
            LIMIT 50
        """)
        rows = cur.fetchall()
        cur.close(); db.close()

        # Serialise datetime / Decimal objects to JSON-safe types
        def serialize(row):
            out = {}
            for k, v in row.items():
                if hasattr(v, 'isoformat'):
                    out[k] = v.isoformat()
                elif hasattr(v, '__float__'):   # Decimal
                    out[k] = float(v)
                else:
                    out[k] = v
            return out

        return jsonify([serialize(r) for r in rows])
    except Exception as e:
        print(f"[ERROR] vehicles_list: {e}")
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  **UPDATED IR TRIGGER ENDPOINTS - IR-BASED TIMING**
# ══════════════════════════════════════════════════════════════

@app.route('/ir_entry', methods=['POST'])
def ir_entry():
    """
    **NEW: Entry IR now records entry_time immediately**
    When IR_ENTRY triggers, we record the entry time and slot assignment
    immediately, before camera scanning.
    """
    global ir_entry_triggered, ir_busy, ir_entry_last, pending_entry
    now = time.time()
    if ir_busy:
        return jsonify({"triggered": False, "reason": "busy"})
    if now - ir_entry_last < IR_COOLDOWN:
        return jsonify({"triggered": False,
                        "reason": f"cooldown {int(IR_COOLDOWN - (now - ir_entry_last))}s"})
    
    # **NEW: Find available slot and record entry time immediately**
    try:
        db  = get_db()
        cur = db.cursor()
        cur.execute("SELECT DISTINCT slot_number FROM slots WHERE status='OCCUPIED'")
        occupied  = [r[0] for r in cur.fetchall()]
        available = [s for s in ALL_SLOTS if s not in occupied]

        if not available:
            cur.close(); db.close()
            return jsonify({"triggered": False, "reason": "All slots full"})

        slot_number = available[0]
        entry_time  = datetime.now()

        # **NEW: Store entry data in pending_entry for camera to use later**
        pending_entry = {
            "slot_number": slot_number,
            "entry_time": entry_time,
            "ts": now
        }

        cur.close(); db.close()
        print(f"[IR_ENTRY] Entry IR triggered - Slot {slot_number} reserved, entry_time: {entry_time}")
        
    except Exception as e:
        print(f"[ERROR] ir_entry slot assignment: {e}")
        return jsonify({"triggered": False, "reason": "Database error"})

    ir_entry_triggered = True
    ir_busy            = True
    ir_entry_last      = now
    print("[IR1] Entry triggered")
    return jsonify({"triggered": True, "slot": slot_number})


@app.route('/ir_exit', methods=['POST'])
def ir_exit():
    """
    **NEW: Exit IR now records exit_time immediately**
    When IR_EXIT triggers, we record the exit time immediately,
    before camera scanning.
    """
    global ir_exit_triggered, ir_busy, ir_exit_last, pending_exit
    now = time.time()
    if ir_busy:
        return jsonify({"triggered": False, "reason": "busy"})
    if now - ir_exit_last < IR_COOLDOWN:
        return jsonify({"triggered": False,
                        "reason": f"cooldown {int(IR_COOLDOWN - (now - ir_exit_last))}s"})
    
    # **NEW: Record exit time immediately when IR triggers**
    exit_time = datetime.now()
    pending_exit = {
        "vehicle_id": None,
        "fare":       None,
        "order_id":   None,
        "slot":       None,
        "exit_time": exit_time,  # **NEW: Store exit time now**
        "ts":         now
    }
    
    ir_exit_triggered = True
    ir_busy           = True
    ir_exit_last      = now
    print(f"[IR2] Exit triggered - exit_time recorded: {exit_time}")
    return jsonify({"triggered": True})


@app.route('/ir_status', methods=['GET'])
def ir_status():
    return jsonify({"entry": ir_entry_triggered, "exit": ir_exit_triggered})


@app.route('/clear_ir', methods=['POST'])
def clear_ir():
    global ir_entry_triggered, ir_exit_triggered, ir_busy, pending_entry
    data  = request.get_json(silent=True) or {}
    which = data.get('which', 'both')
    if which in ('entry', 'both'): 
        ir_entry_triggered = False
        pending_entry = {"slot_number": None, "entry_time": None, "ts": 0.0}
    if which in ('exit',  'both'): 
        ir_exit_triggered  = False
    ir_busy = False
    print(f"[IR] Cleared: {which}")
    return jsonify({"message": f"Cleared {which}"})


# ══════════════════════════════════════════════════════════════
#  **UPDATED CAPTURE ENTRY - Uses pre-recorded entry_time**
# ══════════════════════════════════════════════════════════════

@app.route('/capture_entry', methods=['POST'])
def capture_entry():
    """
    **UPDATED: Uses entry_time from IR_ENTRY trigger**
    Camera scanning now only needs to identify the vehicle and save it
    to the database using the pre-recorded entry_time and slot.
    """
    try:
        if 'image' not in request.files:
            return jsonify({"plate": "UNKN", "status": "error", "message": "No image"})
        image_bytes = request.files['image'].read()
        if len(image_bytes) < 5000:
            return jsonify({"plate": "UNKN", "status": "error", "message": "Image too small"})

        plate = extract_plate(image_bytes) or 'UNKN'

        # **NEW: Check if we have pending entry data from IR trigger**
        if not pending_entry.get("slot_number") or not pending_entry.get("entry_time"):
            print("[ENTRY] No pending entry data - IR must trigger first")
            return jsonify({"plate": plate, "status": "error", 
                           "message": "IR entry must trigger first"})

        slot_number = pending_entry["slot_number"]
        entry_time  = pending_entry["entry_time"]
        vehicle_id  = plate if plate != 'UNKN' else ("VH" + str(int(time.time()))[-6:])

        db  = get_db()
        cur = db.cursor()
        
        # **UPDATED: Use pre-recorded entry_time from IR trigger**
        cur.execute("""
            INSERT INTO vehicles
              (vehicle_id, slot_number, entry_time, payment_status)
            VALUES (%s, %s, %s, 'pending')
            ON DUPLICATE KEY UPDATE
              slot_number         = VALUES(slot_number),
              entry_time          = VALUES(entry_time),
              exit_time           = NULL,
              duration_mins       = 0,
              fare_amount         = NULL,
              payment_status      = 'pending',
              razorpay_order_id   = NULL,
              razorpay_payment_id = NULL
        """, (vehicle_id, slot_number, entry_time))

        cur.execute("""
            SELECT COUNT(*) FROM slots
            WHERE slot_number = %s AND status = 'OCCUPIED'
        """, (slot_number,))
        already = cur.fetchone()[0]
        if already == 0:
            cur.execute("""
                INSERT INTO slots (slot_number, vehicle_id, entry_time, status)
                VALUES (%s, %s, %s, 'OCCUPIED')
            """, (slot_number, vehicle_id, entry_time))

        db.commit(); cur.close(); db.close()
        
        # **NEW: Clear pending entry after successful save**
        global pending_entry
        pending_entry = {"slot_number": None, "entry_time": None, "ts": 0.0}
        
        print(f"[ENTRY] plate={plate} vehicle_id={vehicle_id} slot={slot_number} entry_time={entry_time}")
        return jsonify({
            "plate":      plate,
            "vehicle_id": vehicle_id,
            "slot":       slot_number,
            "status":     "saved",
            "message":    f"Entry recorded — Slot {slot_number} (IR-timed)"
        })
    except Exception as e:
        print(f"[ERROR] capture_entry: {e}")
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  **UPDATED CAPTURE EXIT - Uses pre-recorded exit_time**
# ══════════════════════════════════════════════════════════════

@app.route('/capture_exit', methods=['POST'])
def capture_exit():
    """
    **UPDATED: Uses exit_time from IR_EXIT trigger**
    Camera scanning now only needs to identify the vehicle and calculate fare
    using the pre-recorded exit_time from IR trigger.
    """
    global pending_exit, ir_busy, ir_exit_triggered
    try:
        if 'image' not in request.files:
            return jsonify({"plate": "UNKN", "status": "error", "message": "No image"})
        image_bytes = request.files['image'].read()
        if len(image_bytes) < 5000:
            return jsonify({"plate": "UNKN", "status": "error", "message": "Image too small"})

        plate = extract_plate(image_bytes) or 'UNKN'

        ir_exit_triggered = False
        ir_busy           = False

        if plate == 'UNKN':
            print("[EXIT] OCR failed — plate unreadable")
            return jsonify({"plate": "UNKN", "status": "unknown",
                            "message": "Could not read plate"})

        # **NEW: Check if we have pending exit data from IR trigger**
        if not pending_exit.get("exit_time"):
            print("[EXIT] No pending exit data - IR must trigger first")
            return jsonify({"plate": plate, "status": "error", 
                           "message": "IR exit must trigger first"})

        matched_row, dist, match_type = match_plate_in_db(plate)

        if not match_type:
            print(f"[EXIT] Plate {plate} NOT found in DB (dist={dist})")
            return jsonify({"plate": plate, "status": "denied",
                            "message": "Plate not in database"})

        # **UPDATED: Use pre-recorded exit_time from IR trigger**
        exit_time      = pending_exit["exit_time"]  # **NEW: From IR trigger**
        vehicle_id     = matched_row['vehicle_id']
        slot_number    = matched_row['slot_number']
        entry_time_val = matched_row['entry_time']

        # **Calculate duration based on IR-triggered entry and exit times**
        duration_secs = (exit_time - entry_time_val).total_seconds()
        duration_mins = round(duration_secs / 60, 2)
        fare          = float(max(round((duration_secs / 3600) * RATE_PER_HOUR, 2), MINIMUM_FARE))
        fare_paise    = int(fare * 100)

        try:
            order    = razorpay_client.order.create(
                {'amount': fare_paise, 'currency': 'INR', 'receipt': vehicle_id})
            order_id = order['id']
        except Exception as rz:
            print(f"[RAZORPAY ERROR] {rz}")
            order_id = "order_fallback_" + vehicle_id

        db  = get_db()
        cur = db.cursor()
        cur.execute("""
            UPDATE vehicles
            SET exit_time=%s, duration_mins=%s, fare_amount=%s, razorpay_order_id=%s
            WHERE vehicle_id=%s
        """, (exit_time, duration_mins, fare, order_id, vehicle_id))
        cur.execute("""
            UPDATE slots SET exit_time=%s, duration_mins=%s, fare=%s, status='AVAILABLE'
            WHERE slot_number=%s AND status='OCCUPIED'
            ORDER BY entry_time DESC LIMIT 1
        """, (exit_time, duration_mins, fare, slot_number))
        db.commit(); cur.close(); db.close()

        pending_exit.update({
            "vehicle_id": vehicle_id,
            "fare":       fare,
            "order_id":   order_id,
            "slot":       slot_number
        })

        pay_url   = f"https://{SERVER_IP}:{HTTPS_PORT}/pay?vehicle_id={vehicle_id}"
        match_msg = (f"Exit granted (fuzzy match dist={dist})"
                     if match_type == 'fuzzy' else "Exit granted")
        print(f"[EXIT] {match_msg} | plate={plate} vehicle={vehicle_id} fare=Rs.{fare}")
        print(f"[TIMING] Entry: {entry_time_val} → Exit: {exit_time} = {duration_mins} mins")

        return jsonify({
            "plate":      plate,
            "vehicle_id": vehicle_id,
            "slot":       slot_number,
            "fare":       fare,
            "order_id":   order_id,
            "pay_url":    pay_url,
            "status":     "granted",
            "message":    match_msg
        })
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  VEHICLE EXIT — ESP32 polls this (unchanged)
# ══════════════════════════════════════════════════════════════

@app.route('/vehicle_exit', methods=['POST'])
def vehicle_exit():
    global pending_exit
    try:
        now  = time.time()
        data = request.json or {}

        if (pending_exit.get("vehicle_id")
                and (now - pending_exit.get("ts", 0)) < PENDING_EXIT_TTL):

            vehicle_id = pending_exit["vehicle_id"]
            fare       = pending_exit["fare"]
            order_id   = pending_exit["order_id"]
            pay_url    = f"https://{SERVER_IP}:{HTTPS_PORT}/pay?vehicle_id={vehicle_id}"
            print(f"[VEHICLE_EXIT] Returning result: {vehicle_id} Rs.{fare}")

            pending_exit = {"vehicle_id": None, "fare": None,
                            "order_id": None, "slot": None, "exit_time": None, "ts": 0.0}

            return jsonify({
                "message":    "Exit recorded",
                "vehicle_id": vehicle_id,
                "slot":       data.get('slot_number', -1),
                "fare":       fare,
                "order_id":   order_id,
                "pay_url":    pay_url
            })

        print("[VEHICLE_EXIT] pending_exit not ready — ESP32 should retry")
        return jsonify({"vehicle_id": "no_result", "fare": 0,
                        "message": "Camera scan not complete yet — retry"})

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  SLOT ENDPOINTS  (unchanged)
# ══════════════════════════════════════════════════════════════

@app.route('/slot_status', methods=['GET'])
def slot_status():
    try:
        db  = get_db()
        cur = db.cursor()
        cur.execute("SELECT DISTINCT slot_number FROM slots WHERE status='OCCUPIED'")
        occupied  = [r[0] for r in cur.fetchall()]
        cur.close(); db.close()
        available = [s for s in ALL_SLOTS if s not in occupied]
        print(f"[STATUS] Occupied:{occupied} Available:{available}")
        return jsonify({"occupied": occupied, "available": available,
                        "any_free": len(available) > 0})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/slot_occupied', methods=['POST'])
def slot_occupied():
    data        = request.get_json(force=True)
    slot_number = data.get('slot_number')
    try:
        db  = get_db()
        cur = db.cursor()
        cur.execute("""UPDATE slots SET status='OCCUPIED'
                       WHERE slot_number=%s AND exit_time IS NULL
                       ORDER BY entry_time DESC LIMIT 1""", (slot_number,))
        db.commit(); cur.close(); db.close()
        print(f"[SLOT] Slot {slot_number} confirmed OCCUPIED")
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  PAYMENT ENDPOINTS  (unchanged)
# ══════════════════════════════════════════════════════════════

@app.route('/payment_status', methods=['GET'])
def payment_status():
    vehicle_id = request.args.get('vehicle_id', '').strip()
    if not vehicle_id or vehicle_id in ['ERR', 'UNKNOWN', 'no_result', '']:
        return jsonify({'status': 'not_found', 'fare': 0})
    db     = get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT payment_status, fare_amount FROM vehicles WHERE vehicle_id=%s",
                   (vehicle_id,))
    row = cursor.fetchone()
    cursor.close(); db.close()
    if row:
        print(f"[POLL] {vehicle_id} -> {row['payment_status']}")
        return jsonify({'status': row['payment_status'], 'fare': float(row['fare_amount'] or 0)})
    return jsonify({'status': 'not_found', 'fare': 0})


@app.route('/confirm_payment', methods=['POST'])
def confirm_payment():
    data       = request.get_json()
    vehicle_id = data.get('vehicle_id')
    payment_id = data.get('payment_id')
    if not vehicle_id or not payment_id:
        return jsonify({'success': False}), 400
    db     = get_db()
    cursor = db.cursor()
    cursor.execute("""UPDATE vehicles SET payment_status='paid', razorpay_payment_id=%s
                      WHERE vehicle_id=%s""", (payment_id, vehicle_id))
    db.commit(); cursor.close(); db.close()
    print(f"[PAID] {vehicle_id} | {payment_id}")
    return jsonify({'success': True})


# ══════════════════════════════════════════════════════════════
#  PAY PAGE  (unchanged)
# ══════════════════════════════════════════════════════════════

WAITING_SPINNER_HTML = '''<!DOCTYPE html><html><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Smart Parking</title>
<style>
body{font-family:Arial;background:#f0f4f8;display:flex;justify-content:center;
align-items:center;min-height:100vh}
.card{background:white;border-radius:16px;padding:40px;text-align:center;
max-width:360px;width:100%;box-shadow:0 8px 30px rgba(0,0,0,.12)}
.spinner{width:44px;height:44px;border:4px solid #e5e7eb;border-top:4px solid #2563eb;
border-radius:50%;animation:spin 1s linear infinite;margin:20px auto}
@keyframes spin{to{transform:rotate(360deg)}}
</style>
<script>setTimeout(()=>location.reload(), 3000)</script>
</head>
<body><div class="card">
  <div style="font-size:3rem">&​#x1F17F;</div>
  <h2 style="color:#1e3a5f;margin-top:10px">Smart Parking</h2>
  <div class="spinner"></div>
  <p style="color:#6b7280">{{ msg }}</p>
</div></body></html>'''


@app.route('/pay')
def pay_page():
    vehicle_id = request.args.get('vehicle_id')
    db     = get_db()
    cursor = db.cursor(dictionary=True)
    if vehicle_id:
        cursor.execute("SELECT * FROM vehicles WHERE vehicle_id=%s", (vehicle_id,))
    else:
        cursor.execute("""SELECT * FROM vehicles WHERE payment_status='pending'
                          ORDER BY created_at DESC LIMIT 1""")
    vehicle = cursor.fetchone()
    cursor.close(); db.close()

    if not vehicle:
        return render_template_string(WAITING_SPINNER_HTML,
                                      msg="Waiting for vehicle at exit gate...")

    if vehicle.get('fare_amount') is None:
        return render_template_string(
            WAITING_SPINNER_HTML,
            msg="Vehicle detected — waiting for exit scan to calculate fare...")

    if vehicle['payment_status'] == 'paid':
        return render_template_string('''<!DOCTYPE html><html><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font-family:Arial;background:#f0f4f8;display:flex;justify-content:center;
align-items:center;min-height:100vh}
.card{background:white;border-radius:16px;padding:40px;text-align:center;
max-width:360px;width:100%;box-shadow:0 8px 30px rgba(0,0,0,.12)}</style></head>
<body><div class="card"><div style="font-size:3rem">&​#x2705;</div>
<h2 style="color:#166534;margin-top:10px">Already Paid!</h2>
<p style="color:#6b7280;margin-top:8px">Vehicle <b>{{ vid }}</b> has paid.<br>
Exit gate opens shortly.</p></div></body></html>''', vid=vehicle['vehicle_id'])

    fare_paise    = int(float(vehicle['fare_amount']) * 100)
    pay_url       = f"https://{SERVER_IP}:{HTTPS_PORT}/pay?vehicle_id={vehicle['vehicle_id']}"
    is_real_order = (vehicle.get('razorpay_order_id') and
                     not vehicle['razorpay_order_id'].startswith('order_fallback_'))

    return render_template_string('''<!DOCTYPE html><html><head>
<title>Pay Parking Fare</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:Arial,sans-serif;background:#f0f4f8;display:flex;justify-content:center;
     align-items:center;min-height:100vh;padding:20px}
.card{background:white;border-radius:16px;padding:36px 28px;max-width:400px;width:100%;
      text-align:center;box-shadow:0 8px 30px rgba(0,0,0,.12)}
.plate-badge{background:#f0fdf4;border:2px solid #86efac;border-radius:8px;padding:10px;
             margin-bottom:14px;font-size:1.4rem;font-weight:bold;color:#166534;
             letter-spacing:5px}
.plate-label{font-size:.75rem;color:#6b7280;margin-bottom:4px}
.fare-box{background:linear-gradient(135deg,#1e40af,#3b82f6);border-radius:12px;
          padding:20px;color:white;margin-bottom:16px}
.fare-amount{font-size:2.5rem;font-weight:700}
.qr-box{border:2px dashed #3b82f6;border-radius:12px;padding:16px;
        margin-bottom:16px;background:#eff6ff}
.test-card{background:#fef3c7;border-radius:10px;padding:12px;font-size:.78rem;
           color:#92400e;text-align:left;margin-bottom:14px}
.warn-box{background:#fef2f2;border:1px solid #fca5a5;border-radius:10px;padding:12px;
          font-size:.78rem;color:#991b1b;text-align:left;margin-bottom:14px}
.btn{background:#16a34a;color:white;border:none;padding:16px;font-size:1.05rem;
     font-weight:700;border-radius:10px;cursor:pointer;width:100%}
.btn:hover{background:#15803d}
.btn-manual{background:#2563eb;color:white;border:none;padding:14px;font-size:.95rem;
            font-weight:700;border-radius:10px;cursor:pointer;width:100%;margin-top:10px}
.success{display:none;background:#dcfce7;border:1px solid #86efac;border-radius:10px;
         padding:24px;margin-top:16px;color:#166534;line-height:1.8}
</style></head><body>
<div class="card">
  <div style="font-size:2.5rem;margin-bottom:8px">&​#x1F17F;</div>
  <h2 style="color:#1e3a5f;margin-bottom:4px">Smart Parking Payment</h2>
  <p style="color:#6b7280;font-size:.82rem;margin-bottom:16px">Pay to open exit gate</p>

  <div class="plate-label">Vehicle Number (Scanned)</div>
  <div class="plate-badge">{{ vehicle.vehicle_id }}</div>

  <div class="fare-box">
    <div style="font-size:.82rem;opacity:.85;margin-bottom:4px">Total Parking Fare</div>
    <div class="fare-amount">&​#8377;{{ "%.0f"|format(vehicle.fare_amount) }}</div>
    <div style="font-size:.78rem;opacity:.85;margin-top:4px">Slot {{ vehicle.slot_number }}</div>
  </div>

  <div class="qr-box">
    <div style="font-size:.82rem;color:#1e40af;font-weight:700;margin-bottom:10px">Scan to Pay</div>
    <canvas id="qrCanvas"></canvas>
    <div style="font-size:.72rem;color:#6b7280;margin-top:8px">Scan with any camera to open on your phone</div>
  </div>

  {% if not is_real_order %}
  <div class="warn-box">Razorpay offline — use Manual Confirm for testing</div>
  {% endif %}

  {% if is_real_order %}
  <div class="test-card">
    <b style="display:block;margin-bottom:6px">Test Payment Details:</b>
    UPI: success@razorpay<br>
    Card: 5267 3181 8797 5449 | Exp: 02/26 | CVV: 123
  </div>
  <button class="btn" id="payBtn" onclick="payNow()">
    Pay &​#8377;{{ "%.0f"|format(vehicle.fare_amount) }} Now
  </button>
  {% else %}
  <button class="btn-manual" onclick="manualConfirm()">Manual Confirm (Test)</button>
  {% endif %}

  <p style="margin-top:12px;font-size:.72rem;color:#9ca3af">Secured by Razorpay TEST Mode</p>
  <div class="success" id="successBox">
    <div style="font-size:3rem">&​#x2705;</div>
    <strong>Payment Successful!</strong><br>
    &​#8377;{{ "%.0f"|format(vehicle.fare_amount) }} received!<br>
    Exit gate is opening now — Drive safe!
  </div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
<script src="https://checkout.razorpay.com/v1/checkout.js"></script>
<script>
new QRCode(document.getElementById("qrCanvas"),{
  text:"{{ pay_url }}",width:180,height:180,
  colorDark:"#1e3a5f",colorLight:"#eff6ff",
  correctLevel:QRCode.CorrectLevel.H
});

function payNow(){
  var btn=document.getElementById('payBtn');
  btn.disabled=true; btn.innerText='Opening payment...';
  new Razorpay({
    key:'{{ razorpay_key }}', amount:{{ fare_paise }}, currency:'INR',
    name:'Smart Parking',
    description:'Parking Fare - Slot {{ vehicle.slot_number }}',
    order_id:'{{ order_id }}', theme:{color:'#1e40af'},
    handler:function(r){
      fetch('/confirm_payment',{method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({payment_id:r.razorpay_payment_id,
                             vehicle_id:'{{ vehicle.vehicle_id }}'})
      }).then(r=>r.json()).then(d=>{
        if(d.success){
          document.getElementById('payBtn').style.display='none';
          document.getElementById('successBox').style.display='block';
        }
      });
    },
    modal:{ondismiss:function(){
      btn.disabled=false;
      btn.innerText='Pay &​#8377;{{ "%.0f"|format(vehicle.fare_amount) }} Now';
    }}
  }).open();
}

function manualConfirm(){
  fetch('/confirm_payment',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({payment_id:'manual_{{ vehicle.vehicle_id }}',
                         vehicle_id:'{{ vehicle.vehicle_id }}'})
  }).then(r=>r.json()).then(d=>{
    if(d.success) document.getElementById('successBox').style.display='block';
  });
}
</script></body></html>
''',
    vehicle=vehicle, razorpay_key=RAZORPAY_KEY_ID,
    order_id=vehicle['razorpay_order_id'],
    fare_paise=fare_paise, pay_url=pay_url,
    is_real_order=is_real_order)


# ══════════════════════════════════════════════════════════════
#  CAMERA PAGE  (unchanged)
# ══════════════════════════════════════════════════════════════

@app.route('/camera')
def camera_page():
    return render_template_string('''<!DOCTYPE html><html><head>
  <title>Smart Parking Camera</title>
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
  <style>
    *{margin:0;padding:0;box-sizing:border-box}
    body{font-family:Arial,sans-serif;background:#0d0d0d;color:white;
         display:flex;flex-direction:column;align-items:center;min-height:100vh;padding:12px}
    h2{color:#4ab8b8;font-size:1.1rem;margin:10px 0}
    .badge{font-size:.75rem;padding:4px 10px;border-radius:20px;margin:4px 0;
           background:#1a2e1a;border:1px solid #5cb85c;color:#5cb85c}
    .status{background:#1a1a2e;border:1px solid #4ab8b8;border-radius:10px;
            padding:10px 16px;margin:8px 0;width:100%;max-width:400px;text-align:center}
    .sval{font-size:1rem;font-weight:bold;color:#4ab8b8;margin-top:2px}
    .mode-bar{display:flex;gap:8px;margin:6px 0;width:100%;max-width:400px}
    .mode-pill{flex:1;padding:6px;border-radius:8px;text-align:center;
               font-size:.78rem;font-weight:bold;border:2px solid transparent}
    .mode-entry{background:#0d2e0d;border-color:#5cb85c;color:#5cb85c}
    .mode-exit{background:#2e0d0d;border-color:#e85c5c;color:#e85c5c}
    .mode-idle{background:#1a1a2e;border-color:#333;color:#555}
    .vidwrap{position:relative;width:100%;max-width:400px;margin:8px 0}
    video{width:100%;border-radius:10px;border:2px solid #333;display:block}
    canvas{display:none}
    .overlay{position:absolute;top:0;left:0;width:100%;height:100%;
             border-radius:10px;border:3px solid transparent;pointer-events:none;transition:border-color .3s}
    .scanning-entry{border:3px solid #5cb85c!important;animation:pg .8s infinite}
    .scanning-exit{border:3px solid #e85c5c!important;animation:pr .8s infinite}
    @keyframes pg{0%,100%{border-color:#5cb85c}50%{border-color:#fff}}
    @keyframes pr{0%,100%{border-color:#e85c5c}50%{border-color:#fff}}
    .cdbox{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);
           font-size:7rem;font-weight:bold;color:white;display:none;text-shadow:0 0 40px #4ab8b8}
    .flash{position:absolute;top:0;left:0;width:100%;height:100%;
           background:white;border-radius:10px;opacity:0;pointer-events:none;transition:opacity .1s}
    .result{border-radius:10px;padding:16px;margin:8px 0;
            width:100%;max-width:400px;text-align:center;display:none}
    .result.saved,.result.granted{background:#0d2e0d;border:2px solid #5cb85c}
    .result.denied{background:#2e0d0d;border:2px solid #e85c5c}
    .result.unknown{background:#2e1a0d;border:2px solid #f0ad4e}
    .plate{font-size:2.2rem;font-weight:bold;letter-spacing:6px}
    .result.saved .plate,.result.granted .plate{color:#5cb85c}
    .result.denied .plate{color:#e85c5c}
    .result.unknown .plate{color:#f0ad4e}
    .extra{font-size:1rem;color:#aaa;margin-top:6px}
    .rmsg{font-size:.82rem;color:#aaa;margin-top:6px}
    .btn{background:#1a1a2e;border:1px solid #4ab8b8;color:#4ab8b8;
         padding:8px 20px;border-radius:8px;margin:4px;font-size:.9rem;cursor:pointer}
    .btn-row{display:flex;gap:4px;margin-top:6px}
    .tip{font-size:.75rem;color:#444;text-align:center;margin-top:8px}
  </style>
</head><body>
  <h2>&​#x1F17F; Smart Parking Camera</h2>
  <div id="badge" class="badge">Checking screen lock...</div>
  <div class="mode-bar">
    <div class="mode-pill mode-idle" id="mode-entry">IR1 Entry</div>
    <div class="mode-pill mode-idle" id="mode-exit">IR2 Exit</div>
  </div>
  <div class="status">
    <div style="font-size:.72rem;color:#666">Status</div>
    <div class="sval" id="sval">Starting...</div>
  </div>
  <div class="vidwrap">
    <video id="video" autoplay playsinline muted></video>
    <div class="overlay" id="overlay"></div>
    <div class="cdbox" id="cdbox"></div>
    <div class="flash" id="flash"></div>
  </div>
  <canvas id="canvas"></canvas>
  <div class="result" id="result">
    <div class="plate" id="plateVal"></div>
    <div class="extra" id="extraInfo"></div>
    <div class="rmsg" id="rmsg"></div>
  </div>
  <div class="btn-row">
    <button class="btn" onclick="manualCapture('entry')">Manual Entry</button>
    <button class="btn" onclick="manualCapture('exit')">Manual Exit</button>
  </div>
  <p class="tip">IR1 = Entry lane &​nbsp;|&​nbsp; IR2 = Exit lane</p>

<script>
  var capturing=false,safetyTimer=null;

  async function requestWakeLock(){
    try{ await navigator.wakeLock.request('screen');
      document.getElementById('badge').innerText='Screen will stay ON';}
    catch(e){ document.getElementById('badge').innerText='Keep screen ON manually';
      document.getElementById('badge').style.color='#f0ad4e';}
  }
  document.addEventListener('visibilitychange',async()=>{
    if(document.visibilityState==='visible') await requestWakeLock();
  });

  async function startCam(){
    try{
      var s=await navigator.mediaDevices.getUserMedia({
        video:{facingMode:'environment',width:{ideal:1920},height:{ideal:1080}}
      });
      var v=document.getElementById('video');
      v.srcObject=s;
      v.onloadedmetadata=()=>setSval('Camera ready — waiting for IR...');
    }catch(e){ setSval('Camera error: '+e.message);}
  }

  setInterval(function(){
    if(capturing) return;
    fetch('/ir_status').then(r=>r.json()).then(d=>{
      if(d.entry&&!capturing) startCountdown('entry');
      else if(d.exit&&!capturing) startCountdown('exit');
    }).catch(()=>{});
  },800);

  function setSval(m){document.getElementById('sval').innerText=m;}

  function setModePill(mode){
    document.getElementById('mode-entry').className='mode-pill '+(mode==='entry'?'mode-entry':'mode-idle');
    document.getElementById('mode-exit').className='mode-pill '+(mode==='exit'?'mode-exit':'mode-idle');
  }

  function fullReset(){
    capturing=false;
    if(safetyTimer){clearTimeout(safetyTimer);safetyTimer=null;}
    setModePill(null);
    document.getElementById('overlay').className='overlay';
    document.getElementById('cdbox').style.display='none';
    document.getElementById('result').style.display='none';
    setSval('Waiting for IR trigger...');
  }

  function manualCapture(mode){
    if(capturing) return;
    clearIR('both'); startCountdown(mode);
  }

  function startCountdown(mode){
    if(capturing) return;
    capturing=true;
    safetyTimer=setTimeout(function(){clearIR('both');fullReset();},40000);
    setModePill(mode);
    document.getElementById('result').style.display='none';
    document.getElementById('overlay').className='overlay '+(mode==='entry'?'scanning-entry':'scanning-exit');
    var cdbox=document.getElementById('cdbox');
    var sec=3; cdbox.innerText=sec; cdbox.style.display='block';
    setSval((mode==='entry'?'Entry':'Exit')+' detected! Capturing in '+sec+'...');
    var t=setInterval(function(){
      sec--;
      if(sec>0){cdbox.innerText=sec;setSval('Capturing in '+sec+'...');}
      else{clearInterval(t);cdbox.style.display='none';doCapture(mode);}
    },1000);
  }

  function doCapture(mode){
    setSval('Snapping image...');
    setTimeout(function(){
      var v=document.getElementById('video');
      var c=document.getElementById('canvas'),ctx=c.getContext('2d');
      c.width=v.videoWidth||1280; c.height=v.videoHeight||720;
      ctx.drawImage(v,0,0,c.width,c.height);
      var fl=document.getElementById('flash');
      fl.style.opacity='1'; setTimeout(()=>fl.style.opacity='0',150);
      setSval('Uploading '+c.width+'x'+c.height+'...');
      c.toBlob(function(blob){
        if(!blob||blob.size<5000){setSval('Image too small');clearIR('both');setTimeout(fullReset,3000);return;}
        var ep=mode==='entry'?'/capture_entry':'/capture_exit';
        var fd=new FormData(); fd.append('image',blob,'plate.jpg');
        fetch(ep,{method:'POST',body:fd})
          .then(r=>r.json())
          .then(d=>{showResult(d,mode);clearIR(mode);setTimeout(fullReset,6000);})
          .catch(e=>{setSval('Upload failed');clearIR('both');setTimeout(fullReset,3000);});
      },'image/jpeg',0.92);
    },800);
  }

  function showResult(d,mode){
    var plate=d.plate||'UNKN',status=d.status||'unknown';
    document.getElementById('overlay').className='overlay';
    var rd=document.getElementById('result');
    rd.className='result '+status;
    document.getElementById('plateVal').innerText=plate;
    var extra='';
    if(d.slot) extra+='Slot: '+d.slot;
    if(d.fare) extra+=(extra?' | ':'')+' Rs.'+d.fare;
    document.getElementById('extraInfo').innerText=extra;
    var msg=status==='saved'?'Entry recorded — Slot '+d.slot:
            status==='granted'?'Exit granted — Rs.'+d.fare+' | Scan QR to pay':
            status==='denied'?'UNAUTHORIZED — plate not in system':
            'Could not read plate';
    document.getElementById('rmsg').innerText=msg;
    rd.style.display='block';
    setSval(mode==='entry'
      ?(plate!=='UNKN'?'Entry: '+plate+' Slot '+d.slot:'Unreadable plate')
      :(status==='granted'?'Pay Rs.'+d.fare+' to exit'
       :status==='denied'?'DENIED: '+plate:'Unreadable plate'));
  }

  function clearIR(which){
    fetch('/clear_ir',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({which:which})}).catch(()=>{});
  }

  requestWakeLock(); startCam();
</script></body></html>''')


# ══ DEBUG / CLEAR ═════════════════════════════════════════════

@app.route('/debug')
def debug():
    try:
        db  = get_db()
        cur = db.cursor(dictionary=True)
        cur.execute("SELECT * FROM slots ORDER BY id DESC LIMIT 10")
        slots = cur.fetchall()
        cur.execute("SELECT * FROM vehicles ORDER BY created_at DESC LIMIT 10")
        vehicles = cur.fetchall()
        cur.close(); db.close()
        def fmt(rows):
            return [{k: str(v) if hasattr(v, 'isoformat') else v
                     for k, v in r.items()} for r in rows]
        return jsonify({"slots": fmt(slots), "vehicles": fmt(vehicles)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/clear')
def clear():
    try:
        db  = get_db()
        cur = db.cursor()
        cur.execute("DELETE FROM vehicles")
        cur.execute("DELETE FROM slots")
        db.commit(); cur.close(); db.close()
        return jsonify({"message": "All records cleared"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════════════
#  DUAL SERVER STARTUP
# ══════════════════════════════════════════════════════════════

def run_http():
    app.run(host='0.0.0.0', port=HTTP_PORT, debug=False, use_reloader=False)

def run_https():
    app.run(host='0.0.0.0', port=HTTPS_PORT, debug=False, use_reloader=False,
            ssl_context='adhoc')

if __name__ == '__main__':
    print("\n=================================================")
    print("  Smart Parking — Dual HTTP + HTTPS Server")
    print("-------------------------------------------------")
    print(f"  ESP32  (HTTP ) : http://{SERVER_IP}:{HTTP_PORT}")
    print(f"  Camera (HTTPS) : https://{SERVER_IP}:{HTTPS_PORT}/camera")
    print(f"  Pay    (HTTPS) : https://{SERVER_IP}:{HTTPS_PORT}/pay")
    print(f"  Debug  (HTTP ) : http://{SERVER_IP}:{HTTP_PORT}/debug")
    print(f"  Clear  (HTTP ) : http://{SERVER_IP}:{HTTP_PORT}/clear")
    print("-------------------------------------------------")
    print("  NEW endpoints for React dashboard:")
    print(f"  Stats  (HTTP ) : http://{SERVER_IP}:{HTTP_PORT}/dashboard_stats")
    print(f"  History(HTTP ) : http://{SERVER_IP}:{HTTP_PORT}/vehicles")
    print("-------------------------------------------------")
    print("  **UPDATED: IR-based entry/exit timing**")
    print("  - Entry IR triggers → records entry_time immediately")
    print("  - Exit IR triggers  → records exit_time immediately")
    print("  - Camera scanning only identifies vehicle plates")
    print("  - Duration calculated from IR-triggered timestamps")
    print("-------------------------------------------------")
    print("  ESP32: SERVER = \"http://10.143.49.148:5000\"")
    print("  Phone: https://10.143.49.148:5001/camera")
    print("  Accept self-signed cert warning once on phone")
    print("=================================================\n")

    t = threading.Thread(target=run_http, daemon=True)
    t.start()
    run_https()